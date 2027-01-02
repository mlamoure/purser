# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A proposed match previews what its bank row is recorded as (#1573,
decision 426): the lines ``GET /matching/proposed`` answers are the lines the
row has once the match is confirmed, and they sum to the bank's amount. Each
test reads the preview, confirms the match and compares; the read writes
nothing.

The synthetic paycheck of ``test_schedule_lines``. Dates come from the pinned
clock (#533); money is Decimal everywhere (guardrail 1).
"""

import random
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session

from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.test_hand_entry_settlement import CHECKING, SAVINGS, _connect, _session
from tests.test_recommended_split import _last_time, _propose
from tests.test_schedule_lines import (
    BONUS,
    LINES,
    PAY,
    SALARY,
    TAXES,
    UNCATEGORIZED,
    _feed,
    _head,
    _lines_of,
    _occurrence,
    _paycheck,
    _seed_pay,
    _split_cards,
    _zero_sum,
    seeded,  # noqa: F401 (fixture re-export)
)
from tests.test_scheduled_split_lines import _entered, _live_merges, _settle_b_rows

SAVINGS_TARGET = f"[{SAVINGS}]"
UNCATEGORIZED_INCOME = "income.uncategorized"
Line = tuple[str, Decimal]
MORE = 5  # proposals


def _written() -> dict[str, int]:
    """Row counts a preview must leave alone. The request itself is one
    ``read`` audit row, as every read is; a write would be a ``change``."""
    tables = ("accounts", "events", "suggestions", "transactions")
    with _session() as session:
        counts = {
            table: session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            for table in tables
        }
        counts["changes"] = session.execute(
            text("SELECT count(*) FROM audit_log WHERE kind = 'change'")
        ).scalar_one()
    return counts


def _preview(client: TestClient, bank: str) -> dict[str, Any]:
    before = _written()
    resp = client.get("/matching/proposed")
    assert resp.status_code == 200, resp.text
    assert _written() == before
    (found,) = [m for m in resp.json() if m["posted_id"] == bank]
    return dict(found)


def _lines(proposal: dict[str, Any]) -> list[Line]:
    return [(line["target"], Decimal(line["amount"])) for line in proposal["recorded_lines"]]


def _took(proposal: dict[str, Any]) -> list[tuple[str, Decimal, Decimal | None]]:
    """(target, difference, scheduled amount) of the line that took it."""
    return [
        (
            line["target"],
            Decimal(line["difference"]),
            Decimal(line["scheduled_amount"]) if line["scheduled_amount"] is not None else None,
        )
        for line in proposal["recorded_lines"]
        if line["difference"] is not None
    ]


def _category(client: TestClient, bank: str) -> str | None:
    category: str | None = client.get(f"/transactions/{_head(bank)}").json()["category_path"]
    return category


def _confirm(client: TestClient, match_id: str) -> None:
    resp = client.post(f"/matching/{match_id}/confirm")
    assert resp.status_code == 200, resp.text


def _previewed_then_confirmed(
    client: TestClient,
    expected: str,
    bank: str,
    amount: str,
    *,
    after_proposal: Callable[[], object] = lambda: None,
) -> dict[str, Any]:
    """The preview, after checking it against the confirmed row."""
    match_id = _propose(expected, bank)
    after_proposal()
    proposal = _preview(client, bank)
    _confirm(client, match_id)
    _assert_recorded(client, bank, amount, proposal)
    return proposal


def _assert_recorded(client: TestClient, bank: str, amount: str, proposal: dict[str, Any]) -> None:
    """The confirmed bank row is what its proposal previewed."""
    lines = _lines(proposal)
    if proposal["asks_first"]:
        # The row takes the category; the lines are its split card's.
        assert _lines_of(client, bank) == []
        assert _category(client, bank) == proposal["recorded_category"]
        (card,) = [c for c in _split_cards(client) if c["draft"]["transaction_id"] == bank]
        assert [(x["target"], Decimal(x["amount"])) for x in card["draft"]["lines"]] == lines
    elif lines:
        assert proposal["recorded_category"] is None
        assert _lines_of(client, bank) == lines
        assert sum((value for _, value in lines), Decimal(0)) == Decimal(amount)
    else:
        assert _lines_of(client, bank) == []
        assert _category(client, bank) == proposal["recorded_category"]
    _zero_sum()


def _paths(client: TestClient) -> set[str]:
    return {c["path"] for c in client.get("/categories").json()}


def _set_account(path: str, change: str) -> None:
    """An account changed behind what was written on it, as an import or an
    older version may have left it."""
    with _session() as session:
        session.execute(text(f"UPDATE accounts SET {change} WHERE path = :p"), {"p": path})
        session.commit()


MARKED = [{**LINES[0]}, {**LINES[1], "takes_difference": True}, {**LINES[2]}]


class TestPlannedOccurrence:
    @pytest.mark.parametrize(
        ("fields", "bank_amount", "took"),
        [
            ({}, "2503.12", (SALARY, "3.12", "4000.00")),
            ({}, "2493.60", (SALARY, "-6.40", "4000.00")),
            ({"difference_target": TAXES}, "2503.12", (TAXES, "3.12", "-900.00")),
            ({"lines": MARKED}, "2503.12", (TAXES, "3.12", "-900.00")),
            (
                {"on_difference": "category", "difference_target": BONUS},
                "2493.60",
                (BONUS, "-6.40", None),
            ),
            # The category is one of the lines: still a line of its own.
            (
                {"on_difference": "category", "difference_target": SALARY},
                "2503.12",
                (SALARY, "3.12", None),
            ),
            ({}, PAY, None),
            ({"on_difference": "ask"}, PAY, None),
            # The difference uses its line up: the line is left out.
            ({"difference_target": TAXES}, "3400.00", None),
        ],
    )
    def test_the_previewed_lines_are_the_confirmed_ones(
        self,
        seeded: None,
        client: TestClient,
        fields: dict[str, Any],
        bank_amount: str,
        took: tuple[str, str, str | None] | None,
    ) -> None:
        schedule = _paycheck(client, **fields)
        bank = _feed(bank_amount)
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, bank_amount
        )
        assert proposal["asks_first"] is False and _lines(proposal)
        assert _took(proposal) == (
            []
            if took is None
            else [(took[0], Decimal(took[1]), Decimal(took[2]) if took[2] else None)]
        )

    def test_money_out(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(
            client,
            category=TAXES,
            lines=[
                {"category": TAXES, "amount": "-80.00"},
                {"category": SAVINGS_TARGET, "amount": "-20.00"},
            ],
        )
        bank = _feed("-106.40")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "-106.40"
        )
        assert _took(proposal) == [(TAXES, Decimal("-6.40"), Decimal("-80.00"))]

    def test_ask_previews_the_lines_the_card_proposes(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client, on_difference="ask")
        bank = _feed("2503.12")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "2503.12"
        )
        assert proposal["asks_first"] is True and proposal["recorded_category"] == SALARY
        assert _took(proposal) == [(SALARY, Decimal("3.12"), Decimal("4000.00"))]
        (card,) = _split_cards(client)
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, bank) == _lines(proposal)
        assert sum(value for _, value in _lines(proposal)) == Decimal("2503.12")

    @pytest.mark.parametrize("gone", ["closed account", "deleted category"])
    def test_a_line_that_can_no_longer_be_written_is_asked(
        self, seeded: None, client: TestClient, gone: str
    ) -> None:
        schedule = _paycheck(client)
        if gone == "closed account":
            ids = {a["path"]: a["id"] for a in client.get("/accounts").json()}
            resp = client.post(f"/accounts/{ids[SAVINGS]}/close", json={})
            assert resp.status_code == 200, resp.text
            left, difference = [SALARY, TAXES], Decimal("-600.00")
        else:
            taxes = next(c["id"] for c in client.get("/categories").json() if c["path"] == TAXES)
            assert client.delete(f"/categories/{taxes}").status_code == 204
            left, difference = [SALARY, SAVINGS_TARGET], Decimal("-900.00")
        bank = _feed()
        proposal = _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, PAY)
        assert proposal["asks_first"] is True
        assert [target for target, _ in _lines(proposal)] == left
        assert _took(proposal) == [(SALARY, difference, Decimal("4000.00"))]
        assert sum(value for _, value in _lines(proposal)) == Decimal(PAY)

    def test_a_line_in_another_currency_is_asked(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        _set_account(SAVINGS, "currency = 'EUR'")
        bank = _feed()
        proposal = _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, PAY)
        assert proposal["asks_first"] is True
        assert [target for target, _ in _lines(proposal)] == [SALARY, TAXES]

    def test_a_line_past_the_limit_is_asked(self, seeded: None, client: TestClient) -> None:
        """The line added for the difference would be the 51st."""
        lines = [{"category": SALARY, "amount": "10.00"}] * 50
        schedule = _paycheck(client, lines=lines, on_difference="category", difference_target=BONUS)
        bank = _feed("503.12")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "503.12"
        )
        assert proposal["asks_first"] is True and len(_lines(proposal)) == 50

    def test_a_pending_bank_row(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        bank = _feed("2503.12", status="pending")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "2503.12"
        )
        assert _took(proposal) == [(SALARY, Decimal("3.12"), Decimal("4000.00"))]

    @pytest.mark.parametrize(
        ("change", "category"), [({"payee": "Renamed Payroll"}, None), ({"category": BONUS}, BONUS)]
    )
    def test_a_bank_row_corrected_after_the_proposal(
        self, seeded: None, client: TestClient, change: dict[str, str], category: str | None
    ) -> None:
        """The match stays on the original; its current row takes the lines,
        or keeps the category the correction chose."""
        schedule = _paycheck(client)
        bank = _feed("2503.12")

        def correct() -> None:
            resp = client.patch(f"/transactions/{bank}", json=change)
            assert resp.status_code == 200, resp.text
            assert _head(bank) != bank

        proposal = _previewed_then_confirmed(
            client,
            _occurrence(client, schedule["id"]),
            bank,
            "2503.12",
            after_proposal=correct,
        )
        assert proposal["recorded_category"] == category
        assert len(_lines(proposal)) == (3 if category is None else 0)

    def test_a_line_on_the_placeholder_creates_no_other(
        self, seeded: None, client: TestClient
    ) -> None:
        """Only a line added for the difference may need a placeholder made."""
        lines = [
            {"category": SALARY, "amount": PAY},
            {"category": UNCATEGORIZED, "amount": "-9.00"},
        ]
        bank = _feed("2500.00")
        assert UNCATEGORIZED_INCOME not in _paths(client)
        schedule = _paycheck(client, lines=lines)
        _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, "2500.00")
        assert UNCATEGORIZED_INCOME not in _paths(client)

    def test_only_account_lines_leave_the_difference_unplaced(
        self, seeded: None, client: TestClient
    ) -> None:
        """No category line can take it: the card, and so the preview, has the
        lines as scheduled, and the client shows what they leave."""
        schedule = _paycheck(
            client,
            category=TAXES,
            lines=[
                {"category": SAVINGS_TARGET, "amount": "-80.00"},
                {"category": SAVINGS_TARGET, "amount": "-20.00"},
            ],
        )
        bank = _feed("-106.40")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "-106.40"
        )
        assert proposal["asks_first"] is True and _took(proposal) == []
        assert sum(value for _, value in _lines(proposal)) == Decimal("-100.00")

    def test_ask_on_a_row_whose_card_was_turned_down_offers_no_lines(
        self, seeded: None, client: TestClient
    ) -> None:
        """A card a person decided stays decided, so none comes after the match."""
        _, bank = _last_time(client)
        (card,) = _split_cards(client)
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        schedule = _paycheck(client, on_difference="ask")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "2503.12"
        )
        assert (proposal["recorded_category"], proposal["recorded_lines"]) == (SALARY, [])
        assert proposal["asks_first"] is False and _split_cards(client) == []


class TestEnteredSplit:
    @pytest.mark.parametrize(
        ("fields", "took"),
        [
            ({}, (SALARY, "3.12", "4000.00")),
            ({"on_difference": "category", "difference_target": BONUS}, (BONUS, "3.12", None)),
            # An entered occurrence never asks: the difference goes on one
            # uncategorized line, a category that need not exist yet.
            ({"on_difference": "ask"}, (UNCATEGORIZED_INCOME, "3.12", None)),
        ],
    )
    def test_an_entered_occurrence(
        self,
        seeded: None,
        client: TestClient,
        fields: dict[str, Any],
        took: tuple[str, str, str | None],
    ) -> None:
        _, occurrence = _entered(client, **fields)
        bank = _feed("2503.12")
        assert UNCATEGORIZED_INCOME not in _paths(client)
        proposal = _previewed_then_confirmed(client, occurrence, bank, "2503.12")
        assert (UNCATEGORIZED_INCOME in _paths(client)) is (took[0] == UNCATEGORIZED_INCOME)
        assert proposal["asks_first"] is False
        assert _took(proposal) == [
            (took[0], Decimal(took[1]), Decimal(took[2]) if took[2] else None)
        ]
        # Its amount on the bank row's account, not on the line's.
        assert Decimal(proposal["expected_row_amount"]) == Decimal(PAY)

    def test_a_line_that_can_no_longer_be_written(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _entered(client)
        _set_account(SAVINGS, "closed_at = now()")
        bank = _feed("2503.12")
        proposal = _previewed_then_confirmed(client, occurrence, bank, "2503.12")
        assert proposal["asks_first"] is True
        assert [target for target, _ in _lines(proposal)] == [SALARY, TAXES]

    def test_a_line_matched_to_its_own_bank_row_keeps_its_amount(
        self, seeded: None, client: TestClient
    ) -> None:
        _connect(CHECKING, SAVINGS)
        _, occurrence = _entered(client)
        _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        _settle_b_rows()
        assert _live_merges() == 1
        bank = _feed("2503.12")
        proposal = _previewed_then_confirmed(client, occurrence, bank, "2503.12")
        assert (SAVINGS_TARGET, Decimal("-600.00")) in _lines(proposal)
        assert _took(proposal) == [(SALARY, Decimal("3.12"), Decimal("4000.00"))]
        assert _live_merges() == 1

    @pytest.mark.parametrize("bank_amount", [PAY, "2503.12"])
    def test_a_manual_split_is_no_schedule_s(
        self, seeded: None, client: TestClient, bank_amount: str
    ) -> None:
        resp = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": SALARY,
                "amount": PAY,
                "date": today().isoformat(),
                "payee": "Example Payer",
                "status": "pending",
            },
        )
        assert resp.status_code == 201, resp.text
        resp = client.put(f"/transactions/{resp.json()['id']}/split", json={"lines": LINES})
        assert resp.status_code == 200, resp.text
        entry = resp.json()["transaction_id"]
        bank = _feed(bank_amount)
        proposal = _previewed_then_confirmed(client, entry, bank, bank_amount)
        assert proposal["schedule_name"] is None and len(_lines(proposal)) == 3
        assert bool(_took(proposal)) is (bank_amount != PAY)
        assert (UNCATEGORIZED_INCOME in _paths(client)) is False


class TestOneCategory:
    def test_the_occurrence_s_category(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, lines=None, amount="80.00", category=BONUS)
        bank = _feed("86.40")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "86.40"
        )
        assert (proposal["recorded_category"], proposal["recorded_lines"]) == (BONUS, [])

    def test_a_category_a_person_chose_stays(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        resp = client.patch(f"/transactions/{_feed()}", json={"category": BONUS})
        assert resp.status_code == 200, resp.text
        bank = resp.json()["id"]
        proposal = _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, PAY)
        assert (proposal["recorded_category"], proposal["recorded_lines"]) == (BONUS, [])

    def test_a_category_chosen_on_the_pending_row_stays(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser.models import Transaction

        schedule = _paycheck(client)
        pending = _feed(status="pending")
        resp = client.patch(f"/transactions/{pending}", json={"category": BONUS})
        assert resp.status_code == 200, resp.text
        bank = _feed()
        with _session() as session:
            old = session.get_one(Transaction, uuid.UUID(pending))
            old.status, old.superseded_by = "void", uuid.UUID(bank)
            session.commit()
        proposal = _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, PAY)
        assert (proposal["recorded_category"], proposal["recorded_lines"]) == (BONUS, [])

    def test_an_entry_with_no_category_leaves_the_row_s(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client, lines=None, amount="-80.00", category=UNCATEGORIZED)
        bank = _feed("-80.00")
        proposal = _previewed_then_confirmed(
            client, _occurrence(client, schedule["id"]), bank, "-80.00"
        )
        assert proposal["recorded_category"] == UNCATEGORIZED


def test_a_transfer_has_its_figures_only(seeded: None, client: TestClient) -> None:
    _connect(CHECKING)
    schedule = _paycheck(
        client, lines=None, amount="-80.00", category=None, counterparty_account=SAVINGS
    )
    bank = _feed("-80.00")
    proposal = _previewed_then_confirmed(client, _occurrence(client, schedule["id"]), bank, "-80")
    assert (proposal["recorded_category"], proposal["recorded_lines"]) == (None, [])
    assert Decimal(proposal["expected_row_amount"]) == Decimal("-80.00")


# ---------------------------------------------------------------------------
# What the read costs: every register view fetches it
# ---------------------------------------------------------------------------


# Each builder's ``i`` gives its proposal amounts, or a category, of its own.


def _pay(i: int) -> list[dict[str, Any]]:
    """Lines of a paycheck of 2500 + 10i."""
    return [{**LINES[0], "amount": f"{4000 + 10 * i}.00"}, *LINES[1:]]


def _deposit(i: int) -> str:
    """Its bank row: 3.12 + i cents over."""
    return _feed(str(Decimal(2500 + 10 * i) + Decimal("3.12") + Decimal(i) / 100))


def _planned(client: TestClient, i: int, **fields: Any) -> tuple[str, str]:
    schedule = _paycheck(client, payee=f"Example Payer {i}", **{"lines": _pay(i), **fields})
    return _occurrence(client, schedule["id"]), _deposit(i)


def _one_category(client: TestClient, i: int) -> tuple[str, str]:
    return _planned(client, i, lines=None, amount="80.00", category=(BONUS, SALARY)[i % 2])


def _recategorized(client: TestClient, i: int) -> tuple[str, str]:
    """The bank row's own category and history are read: a pending's posted
    row, corrected twice."""
    from purser.models import Transaction

    occurrence, bank = _planned(client, i)
    pending = _feed("2503.12", status="pending")
    with _session() as session:
        old = session.get_one(Transaction, uuid.UUID(pending))
        old.status, old.superseded_by = "void", uuid.UUID(bank)
        session.commit()
    for change in ({"category": (BONUS, SALARY)[i % 2]}, {"payee": f"Renamed {i}"}):
        resp = client.patch(f"/transactions/{_head(bank)}", json=change)
        assert resp.status_code == 200, resp.text
    return occurrence, bank


def _by_category(client: TestClient, i: int) -> tuple[str, str]:
    target = f"income.other_{i}"
    resp = client.post(
        "/categories", json={"name": target, "type": "category_income", "path": target}
    )
    assert resp.status_code == 201, resp.text
    return _planned(client, i, on_difference="category", difference_target=target)


def _asking(client: TestClient, i: int) -> tuple[str, str]:
    return _planned(client, i, on_difference="ask")


def _transfer(client: TestClient, i: int) -> tuple[str, str]:
    return _planned(
        client, i, lines=None, amount="80.00", category=None, counterparty_account=SAVINGS
    )


def _entered_split(client: TestClient, i: int) -> tuple[str, str]:
    _, occurrence = _entered(client, payee=f"Example Payer {i}", lines=_pay(i))
    return occurrence, _deposit(i)


def _settled_line(client: TestClient, i: int) -> tuple[str, str]:
    merged = _live_merges()
    if not merged:
        _connect(CHECKING, SAVINGS)
    amount = f"{600 + i}.00"
    lines = [*_pay(i)[:2], {"category": SAVINGS_TARGET, "amount": f"-{amount}"}]
    _, occurrence = _entered(client, payee=f"Example Payer {i}", lines=lines)
    _feed(amount, account=SAVINGS, payee="ACME TRANSFER")
    _settle_b_rows()
    assert _live_merges() == merged + 1
    return occurrence, _deposit(i)


KINDS = {
    "one category": _one_category,
    "bank row with a history": _recategorized,
    "schedule lines": _planned,
    "a category for the difference": _by_category,
    "ask": _asking,
    "transfer": _transfer,
    "entered split": _entered_split,
    "entered split with a matched line": _settled_line,
}


def _statements(client: TestClient, matches: int) -> int:
    from purser.db import get_engine

    seen = 0

    def count(*_: Any) -> None:
        nonlocal seen
        seen += 1

    event.listen(get_engine(), "before_cursor_execute", count)
    try:
        resp = client.get("/matching/proposed")
    finally:
        event.remove(get_engine(), "before_cursor_execute", count)
    assert resp.status_code == 200 and len(resp.json()) == matches, resp.text
    return seen


@pytest.mark.parametrize("kind", KINDS)
def test_more_proposals_add_no_read_of_their_own(
    seeded: None, client: TestClient, kind: str
) -> None:
    pairs = [KINDS[kind](client, i) for i in range(MORE)]
    _propose(*pairs[0])
    one = _statements(client, 1)
    for pair in pairs[1:]:
        _propose(*pair)
    many = _statements(client, MORE)
    # One read per proposal would be four more. Two spare: several merges'
    # rows are read by one statement more than a single merge's.
    assert many <= one + 2, (one, many)


def test_the_category_choice_read_uses_the_audit_indexes(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The audit log grows with every read of the API, and every register
    view runs this statement. A log long enough that a scan would cost more;
    the rollback takes it and its statistics away."""
    from purser import hand_entries

    seen: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "FROM audit_log" in statement:
            seen.append((statement, parameters))

    with migrated_engine.connect() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_log (action, entity_type, entity_id, replacement_id)"
                " SELECT 'transaction.categorize', 'transaction', gen_random_uuid(),"
                " gen_random_uuid() FROM generate_series(1, 20000)"
            )
        )
        conn.execute(text("ANALYZE audit_log"))
        event.listen(conn, "before_cursor_execute", record)
        with Session(bind=conn) as session:
            hand_entries._choice_records(session, [uuid.uuid4(), uuid.uuid4()])
            ((statement, parameters),) = seen
            plan = "\n".join(conn.exec_driver_sql(f"EXPLAIN {statement}", parameters).scalars())
    assert "Seq Scan" not in plan, plan
    assert "entity_type = 'transaction'" in plan.split("audit_log_entity")[1], plan
    assert "audit_log_replacement_id" in plan, plan


def test_one_read_of_many_proposals_mixes_none_up(seeded: None, client: TestClient) -> None:
    """Two proposals of each kind, no two alike, read at once: each is what a
    read of it alone answers, and what confirming it records."""
    # The matched lines first: they run the matcher, which must find no other row.
    kinds = [_settled_line, *(build for build in KINDS.values() if build is not _settled_line)]
    pairs = [kinds[i // 2](client, i) for i in range(2 * len(kinds))]
    alone = {}
    for occurrence, bank in pairs:
        match_id = _propose(occurrence, bank)
        ((alone[bank]),) = client.get("/matching/proposed").json()
        with _session() as session:
            session.execute(text("DELETE FROM matches WHERE id = :m"), {"m": match_id})
            session.commit()

    ids = {bank: _propose(occurrence, bank) for occurrence, bank in pairs}
    together = {m["posted_id"]: m for m in client.get("/matching/proposed").json()}
    assert len(together) == len(pairs)
    for bank, proposal in together.items():
        assert proposal == {**alone[bank], "id": ids[bank]}
    shown = {(m["recorded_category"], m["asks_first"], tuple(_lines(m))) for m in together.values()}
    # One category and a corrected row show a category only, in turn BONUS and
    # SALARY; transfers show neither.
    assert len(shown) == 2 * (len(kinds) - 3) + 3

    order = list(ids)
    random.Random(1573).shuffle(order)
    amounts = {bank: client.get(f"/transactions/{_head(bank)}").json()["amount"] for bank in ids}
    own = {bank: _category(client, bank) for bank in ids}
    for bank in order:
        _confirm(client, ids[bank])
    for bank in order:
        if (together[bank]["recorded_category"], _lines(together[bank])) == (None, []):
            # A transfer with a feed on both sides waits for its other bank
            # row (decision 65): this one is left as it is.
            assert (_category(client, bank), _lines_of(client, bank)) == (own[bank], [])
        else:
            _assert_recorded(client, bank, amounts[bank], together[bank])


def test_a_row_already_split_keeps_its_lines(seeded: None, client: TestClient) -> None:
    schedule = _paycheck(client)
    own = [{"category": SALARY, "amount": "3000.00"}, {"category": TAXES, "amount": "-500.00"}]
    resp = client.put(f"/transactions/{_feed()}/split", json={"lines": own})
    assert resp.status_code == 200, resp.text
    bank = resp.json()["transaction_id"]
    _propose(_occurrence(client, schedule["id"]), bank)
    proposal = _preview(client, bank)
    assert (proposal["recorded_category"], proposal["recorded_lines"]) == (None, [])


@settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    rule=st.sampled_from(["line", "category", "ask", "uncategorized"]),
    entered=st.booleans(),
    cents=st.integers(min_value=1, max_value=700000),
)
def test_any_amount_previews_what_confirming_writes(
    migrated_engine: Engine, client: TestClient, rule: str, entered: bool, cents: int
) -> None:
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed_pay(client)
    amount = str(Decimal(cents) / 100)
    fields: dict[str, Any] = {"on_difference": rule}
    if rule == "category":
        fields["difference_target"] = BONUS
    if entered:
        _, expected = _entered(client, **fields)
    else:
        expected = _occurrence(client, _paycheck(client, **fields)["id"])
    proposal = _previewed_then_confirmed(client, expected, _feed(amount), amount)
    if proposal["asks_first"]:
        assert sum((v for _, v in _lines(proposal)), Decimal(0)) == Decimal(amount)
