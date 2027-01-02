# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A match says where its difference goes, and one match can put it somewhere
else (#1836, decision 493; amends 308, 426).

The synthetic paycheck of ``test_schedule_lines``: 2500.00 into checking,
written as gross pay 4000.00, taxes -900.00 and 600.00 to savings. Money is
Decimal everywhere (guardrail 1).
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.test_hand_entry_settlement import CHECKING, SAVINGS, _session
from tests.test_match_decision import _card
from tests.test_match_preview import (
    UNCATEGORIZED_INCOME,
    _assert_recorded,
    _lines,
    _preview,
    _took,
    _written,
)
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_recommended_split import _propose
from tests.test_schedule_lines import (
    BONUS,
    LINES,
    SALARY,
    TAXES,
    _feed,
    _head,
    _lines_of,
    _match,
    _occurrence,
    _paycheck,
    _split_cards,
    _zero_sum,
    seeded,  # noqa: F401 (fixture re-export)
)
from tests.test_scheduled_split_lines import _entered

D = Decimal


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


AS_WRITTEN = [(SALARY, D("4000")), (TAXES, D("-900")), (f"[{SAVINGS}]", D("-600"))]
OWN = {"on_difference": "category", "difference_target": BONUS}
ESTIMATED = {"amount_type": "estimated", "estimate_basis": "last"}


def _placed(proposal: dict[str, Any]) -> tuple[Any, ...] | None:
    """(amount, more, against, goes, target, before, after)."""
    found = proposal["difference_placement"]
    if found is None:
        return None
    before, after = found["scheduled_amount"], found["new_amount"]
    return (
        D(found["amount"]),
        found["more"],
        found["against"],
        found["goes"],
        found["target"],
        D(before) if before is not None else None,
        D(after) if after is not None else None,
    )


def _rule(client: TestClient, schedule: dict[str, Any]) -> tuple[str, str | None]:
    detail = client.get(f"/schedules/{schedule['id']}").json()
    return detail["on_difference"], detail["difference_target"]


def _confirm(client: TestClient, match_id: str, **body: Any) -> None:
    resp = client.post(f"/matching/{match_id}/confirm", json=body)
    assert resp.status_code == 200, resp.text


def _preview_with(client: TestClient, match_id: str, category: str) -> dict[str, Any]:
    before = _written()
    resp = client.get(f"/matching/{match_id}/preview", params={"difference_category": category})
    assert resp.status_code == 200, resp.text
    assert _written() == before
    out: dict[str, Any] = resp.json()
    return out


class TestWhereItGoes:
    @pytest.mark.parametrize(
        ("fields", "bank", "placed"),
        [
            ({}, "2493.60", ("-6.40", False, "line", SALARY, "4000", "3993.60")),
            ({}, "2880.00", ("380", True, "line", SALARY, "4000", "4380")),
            (OWN, "2493.60", ("-6.40", False, "added", BONUS, None, "-6.40")),
            (
                {"on_difference": "uncategorized"},
                "2493.60",
                ("-6.40", False, "added", UNCATEGORIZED_INCOME, None, "-6.40"),
            ),
            (
                {"on_difference": "ask"},
                "2493.60",
                ("-6.40", False, "ask", SALARY, "4000", "3993.60"),
            ),
        ],
    )
    def test_a_planned_occurrence(
        self, seeded: None, client: TestClient, fields: Any, bank: str, placed: Any
    ) -> None:
        schedule = _paycheck(client, **fields)
        row = _feed(bank)
        _propose(_occurrence(client, schedule["id"]), row)
        proposal = _preview(client, row)
        amount, more, goes, target, before, after = placed
        assert _placed(proposal) == (
            D(amount),
            more,
            "scheduled",
            goes,
            target,
            D(before) if before else None,
            D(after),
        )
        found = proposal["difference_placement"]
        assert found["can_change"] is True and found["can_keep"] is True

    def test_no_difference(self, seeded: None, client: TestClient) -> None:
        row = _feed("2500.00")
        _propose(_occurrence(client, _paycheck(client)["id"]), row)
        assert _preview(client, row)["difference_placement"] is None

    def test_a_line_that_falls_to_zero_is_still_named(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(
            client, lines=[*LINES, {"category": BONUS, "amount": "6.40"}], difference_target=BONUS
        )
        row = _feed("2500.00")
        _propose(_occurrence(client, schedule["id"]), row)
        proposal = _preview(client, row)
        assert _placed(proposal) == (
            D("-6.40"),
            False,
            "scheduled",
            "line",
            BONUS,
            D("6.40"),
            D("0"),
        )
        assert _took(proposal) == [] and _lines(proposal) == AS_WRITTEN

    def test_account_lines_alone_leave_an_amount_to_place(
        self, seeded: None, client: TestClient
    ) -> None:
        resp = client.post(
            "/accounts", json={"name": "Reserve", "type": "savings", "path": "assets.reserve"}
        )
        assert resp.status_code == 201, resp.text
        lines = [
            {"category": f"[{SAVINGS}]", "amount": "-60.00"},
            {"category": "[assets.reserve]", "amount": "-40.00"},
        ]
        schedule = _paycheck(client, lines=lines, category=TAXES)
        row = _feed("-103.00")
        match = _propose(_occurrence(client, schedule["id"]), row)
        proposal = _preview(client, row)
        assert _placed(proposal) == (D("-3"), True, "scheduled", "left", None, None, None)
        # Named, it goes on an added line and nothing is asked.
        again = _preview_with(client, match, TAXES)
        assert _placed(again) == (D("-3"), True, "scheduled", "added", TAXES, None, D("-3"))
        _confirm(client, match, difference_category=TAXES)
        _assert_recorded(client, row, "-103.00", again)
        assert _split_cards(client) == []

    def test_a_single_category(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, lines=None, amount="80.00", category=BONUS)
        row = _feed("86.40")
        match = _propose(_occurrence(client, schedule["id"]), row)
        proposal = _preview(client, row)
        assert _placed(proposal) == (D("6.40"), True, "scheduled", "category", BONUS, None, None)
        assert proposal["difference_placement"]["can_change"] is False
        resp = client.post(f"/matching/{match}/confirm", json={"difference_category": TAXES})
        assert resp.status_code == 422 and "no difference to place" in resp.text
        _confirm(client, match)

    def test_the_lines_and_the_schedule_differ(self, seeded: None, client: TestClient) -> None:
        """A planned estimate of 2600.00 on lines of 2500.00."""
        schedule = _paycheck(client, **OWN, **ESTIMATED, amount="2600.00")
        row = _feed("2980.00")
        _propose(_occurrence(client, schedule["id"]), row)
        proposal = _preview(client, row)
        assert D(proposal["expected_row_amount"]) == D("2600")
        assert _placed(proposal) == (D("480"), True, "lines", "added", BONUS, None, D("480"))


class TestOneLineForTheDifference:
    """The occurrence was entered at its estimate, 100.00 over its lines, so
    it already has a difference line."""

    def _enter(self, client: TestClient, **fields: Any) -> tuple[dict[str, Any], str]:
        return _entered(client, **{**OWN, **ESTIMATED, "amount": "2600.00", **fields})

    @pytest.mark.parametrize(
        ("fields", "target"),
        [
            ({}, BONUS),
            ({"on_difference": "uncategorized", "difference_target": None}, UNCATEGORIZED_INCOME),
        ],
    )
    def test_the_match_leaves_one_line(
        self, seeded: None, client: TestClient, fields: Any, target: str
    ) -> None:
        _, entry = self._enter(client, **fields)
        assert _lines_of(client, entry) == [*AS_WRITTEN, (target, D("100"))]
        row = _feed("2980.00")
        match = _propose(entry, row)
        proposal = _preview(client, row)
        # The comparison is with what was scheduled, the placement with the lines.
        assert D(proposal["expected_row_amount"]) == D("2600")
        assert _placed(proposal) == (D("480"), True, "lines", "added", target, None, D("480"))
        assert _lines(proposal) == [*AS_WRITTEN, (target, D("480"))]
        _confirm(client, match)
        _assert_recorded(client, row, "2980.00", proposal)
        # Undone, the entry has the lines it was entered with.
        assert client.post(f"/matching/{match}/unmatch").is_success
        assert _lines_of(client, row) == []
        _zero_sum()

    def test_matched_again_after_an_undo(self, seeded: None, client: TestClient) -> None:
        schedule, entry = self._enter(client)
        row = _feed("2980.00")
        match = _match(client, entry, row)
        assert client.post(f"/matching/{match}/unmatch").is_success
        reopened = _occurrence(client, schedule["id"])
        assert _lines_of(client, reopened) == [*AS_WRITTEN, (BONUS, D("100"))]
        _match(client, reopened, row)
        assert _lines_of(client, row) == [*AS_WRITTEN, (BONUS, D("480"))]

    def test_the_bank_amount_is_the_lines(self, seeded: None, client: TestClient) -> None:
        _, entry = self._enter(client)
        row = _feed("2500.00")
        _match(client, entry, row)
        assert _lines_of(client, row) == AS_WRITTEN

    def test_the_bank_amount_is_the_estimate(self, seeded: None, client: TestClient) -> None:
        _, entry = self._enter(client)
        row = _feed("2600.00")
        _propose(entry, row)
        proposal = _preview(client, row)
        assert proposal["difference_placement"] is None
        assert _lines(proposal) == [*AS_WRITTEN, (BONUS, D("100"))]

    def test_lines_a_person_edited_stay(self, seeded: None, client: TestClient) -> None:
        _, entry = self._enter(client)
        edited = [
            *LINES,
            {"category": BONUS, "amount": "60.00"},
            {"category": TAXES, "amount": "40"},
        ]
        resp = client.put(f"/transactions/{entry}/split", json={"lines": edited})
        assert resp.status_code == 200, resp.text
        row = _feed("2980.00")
        _propose(resp.json()["transaction_id"], row)
        proposal = _preview(client, row)
        assert _placed(proposal) == (D("380"), True, "scheduled", "added", BONUS, None, D("380"))
        assert _lines(proposal) == [
            *AS_WRITTEN,
            (BONUS, D("60")),
            (TAXES, D("40")),
            (BONUS, D("380")),
        ]

    def test_another_category_takes_the_whole(self, seeded: None, client: TestClient) -> None:
        _, entry = self._enter(client)
        row = _feed("2980.00")
        match = _propose(entry, row)
        proposal = _preview_with(client, match, SALARY)
        assert _placed(proposal) == (D("480"), True, "lines", "line", SALARY, D("4000"), D("4480"))
        _confirm(client, match, difference_category=SALARY)
        _assert_recorded(client, row, "2980.00", proposal)


PAY_LINES = [
    {"category": SALARY, "amount": "100.00"},
    {"category": f"[{SAVINGS}]", "amount": "-20.00"},
]


class TestOneCategoryLeft:
    """Lines that come down to one category are that category, whatever the
    rule: a split needs two."""

    def _entered_without_savings(self, client: TestClient, **fields: Any) -> str:
        """Entered at 80.00 after the savings account closed: Salary 100.00
        and the 20.00 that has nowhere to go."""
        schedule = _paycheck(client, lines=PAY_LINES, amount="80.00", **ESTIMATED, **fields)
        entry = _occurrence(client, schedule["id"])
        accounts = {a["path"]: a["id"] for a in client.get("/accounts").json()}
        assert client.post(f"/accounts/{accounts[SAVINGS]}/close", json={}).is_success
        assert client.post(f"/expected/{entry}/enter").is_success
        assert len(_lines_of(client, entry)) == 2
        return entry

    @pytest.mark.parametrize(
        "fields", [{}, OWN, {"on_difference": "ask"}, {"on_difference": "uncategorized"}]
    )
    def test_the_rest_is_one_category(self, seeded: None, client: TestClient, fields: Any) -> None:
        entry = self._entered_without_savings(client, **fields)
        row = _feed("100.00")
        match = _propose(entry, row)
        proposal = _preview(client, row)
        _confirm(client, match)
        _assert_recorded(client, row, "100.00", proposal)
        if fields.get("on_difference") == "uncategorized":
            assert (proposal["recorded_category"], proposal["recorded_lines"]) == (SALARY, [])
        assert client.post(f"/matching/{match}/unmatch").is_success
        _zero_sum()

    def test_on_its_own_beside_another_bill(self, seeded: None, client: TestClient) -> None:
        from purser import matching

        other = _paycheck(client, lines=None, amount="70.00", payee="Example Tenant")
        entry = self._entered_without_savings(
            client, on_difference="uncategorized", amount_match="any"
        )
        row, exact = _feed("100.00", payee="Acme Payroll"), _feed("70.00", payee="Example Tenant")
        planned = _occurrence(client, other["id"])
        matching.run_matching_job()
        assert _confirmed() >= {(entry, row), (planned, exact)}
        assert client.get(f"/transactions/{_head(row)}").json()["category_path"] == SALARY

    @pytest.mark.parametrize(
        "fields", [{}, OWN, {"on_difference": "ask"}, {"on_difference": "uncategorized"}]
    )
    @pytest.mark.parametrize("entered", [False, True])
    def test_the_chosen_line_falls_to_zero(
        self, seeded: None, client: TestClient, fields: Any, entered: bool
    ) -> None:
        lines = [
            {"category": SALARY, "amount": "100.00"},
            {"category": TAXES, "amount": "-6.40"},
        ]
        if entered:
            _, entry = _entered(client, lines=lines, **fields)
        else:
            entry = _occurrence(client, _paycheck(client, lines=lines, **fields)["id"])
        row = _feed("100.00")
        match = _propose(entry, row)
        proposal = _preview_with(client, match, TAXES)
        _confirm(client, match, difference_category=TAXES)
        _assert_recorded(client, row, "100.00", proposal)
        _zero_sum()


def _confirmed() -> set[tuple[str, str]]:
    with _session() as session:
        rows = session.execute(
            text("SELECT expected_id::text, posted_id::text FROM matches WHERE state = 'confirmed'")
        )
        return {(expected, posted) for expected, posted in rows}


def test_a_match_that_cannot_be_written_stops_no_other(
    seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One refused match is undone by itself; the pass and the job go on."""
    from purser import matching, replacement
    from purser.ledger import LedgerError

    refused = _occurrence(client, _paycheck(client, lines=None, amount="100.00")["id"])
    other = _occurrence(
        client, _paycheck(client, lines=None, amount="70.00", payee="Example Tenant")["id"]
    )
    row, exact = _feed("100.00", payee="Acme Payroll"), _feed("70.00", payee="Example Tenant")
    take = replacement.take

    def refuse(session: Any, *, entry: Any, **rest: Any) -> Any:
        if str(entry.id) == refused:
            raise LedgerError("a split needs at least two lines")
        return take(session, entry=entry, **rest)

    monkeypatch.setattr(replacement, "take", refuse)
    matching.run_matching_job()
    assert _confirmed() == {(other, exact)}
    # Nothing of the refused match is left, so the next pass can write it.
    monkeypatch.setattr(replacement, "take", take)
    matching.run_matching_job()
    assert _confirmed() == {(other, exact), (refused, row)}
    _zero_sum()


class TestChange:
    @pytest.mark.parametrize(
        "fields", [{}, OWN, {"on_difference": "ask"}, {"on_difference": "uncategorized"}]
    )
    @pytest.mark.parametrize("entered", [False, True])
    @pytest.mark.parametrize("to", [TAXES, "income.other"])
    def test_this_match_only(
        self, seeded: None, client: TestClient, fields: Any, entered: bool, to: str
    ) -> None:
        other = {"name": "Other", "type": "category_income", "path": "income.other"}
        assert client.post("/categories", json=other).status_code == 201
        if entered:
            schedule, entry = _entered(client, **fields)
        else:
            schedule = _paycheck(client, **fields)
            entry = _occurrence(client, schedule["id"])
        rule = _rule(client, schedule)
        row = _feed("2493.60")
        match = _propose(entry, row)
        proposal = _preview_with(client, match, to)
        found = _placed(proposal)
        assert found is not None and found[3:5] == ("line" if to == TAXES else "added", to)
        _confirm(client, match, difference_category=to)
        _assert_recorded(client, row, "2493.60", proposal)
        assert _split_cards(client) == [] and _rule(client, schedule) == rule

    def test_a_choice_wins_over_a_marked_line(self, seeded: None, client: TestClient) -> None:
        marked = [{**LINES[0], "takes_difference": True}, *LINES[1:]]
        schedule = _paycheck(client, lines=marked)
        row = _feed("2493.60")
        match = _propose(_occurrence(client, schedule["id"]), row)
        _confirm(client, match, difference_category=TAXES)
        assert (TAXES, D("-906.40")) in _lines_of(client, row)

    @pytest.mark.parametrize(
        ("to", "rule"), [(TAXES, ("line", TAXES)), (BONUS, ("category", BONUS))]
    )
    def test_kept_for_the_schedule(
        self, seeded: None, client: TestClient, to: str, rule: tuple[str, str]
    ) -> None:
        marked = [{**LINES[0], "takes_difference": True}, *LINES[1:]]
        schedule = _paycheck(client, lines=marked)
        row = _feed("2493.60")
        match = _propose(_occurrence(client, schedule["id"]), row)
        _confirm(client, match, difference_category=to, keep_for_schedule=True)
        assert _rule(client, schedule) == rule
        lines = client.get(f"/schedules/{schedule['id']}").json()["lines"]
        assert [x["category"] for x in lines if x["takes_difference"]] == (
            [TAXES] if to == TAXES else []
        )
        # The schedule's choice stays when the match is undone.
        assert client.post(f"/matching/{match}/unmatch").is_success
        assert _rule(client, schedule) == rule

    def test_the_posted_row_takes_it_too(self, seeded: None, client: TestClient) -> None:
        """The bank replaces a pending row by its posted one."""
        from purser.feed import reconcile
        from purser.models import Transaction

        schedule = _paycheck(client)
        pending = _feed("2493.60", status="pending")
        match = _propose(_occurrence(client, schedule["id"]), pending)
        _confirm(client, match, difference_category=BONUS)
        posted = _feed("2493.60")
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert _lines_of(client, posted) == [*AS_WRITTEN, (BONUS, D("-6.40"))]

    def test_through_the_card_and_the_pair(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        row = _feed("2493.60")
        _card(uuid.UUID(_occurrence(client, schedule["id"])), uuid.UUID(row))
        (card,) = client.get("/suggestions", params={"kind": "match"}).json()
        url = f"/suggestions/{card['id']}/decide"
        refused = client.post(url, json={"decision": "reject", "difference_category": BONUS})
        assert refused.status_code == 422, refused.text
        body = {"decision": "accept", "difference_category": BONUS}
        assert client.post(url, json=body).status_code == 200
        assert _lines_of(client, row)[-1] == (BONUS, D("-6.40"))

        other = _paycheck(client, payee="Example Other Payroll")
        again = _feed("2493.60")
        resp = client.post(
            "/matching/match",
            json={
                "expected_id": _occurrence(client, other["id"]),
                "posted_id": again,
                "difference_category": BONUS,
            },
        )
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, again)[-1] == (BONUS, D("-6.40"))

    @pytest.mark.parametrize(
        ("bank", "body", "words"),
        [
            ("2500.00", {"difference_category": BONUS}, "no difference to place"),
            ("2493.60", {"difference_category": CHECKING}, "is an account"),
            ("2493.60", {"keep_for_schedule": True}, "needs difference_category"),
        ],
    )
    def test_refused(
        self, seeded: None, client: TestClient, bank: str, body: Any, words: str
    ) -> None:
        row = _feed(bank)
        match = _propose(_occurrence(client, _paycheck(client)["id"]), row)
        before = _written()
        resp = client.post(f"/matching/{match}/confirm", json=body)
        assert resp.status_code == 422 and words in resp.text, resp.text
        assert _written() == before
        assert client.get(f"/transactions/{_head(row)}").json()["split"] is None

    def test_keeping_it_withdraws_a_proposed_change(self, seeded: None, client: TestClient) -> None:
        """A change offered for the old rule is no longer about the schedule."""
        schedule = _paycheck(client)
        offered = client.patch(
            f"/schedules/{schedule['id']}", json={"on_difference": "ask", "propose": True}
        )
        assert offered.is_success, offered.text

        def cards() -> list[str]:
            resp = client.get("/suggestions", params={"kind": "schedule_update"})
            assert resp.is_success, resp.text
            return [card["status"] for card in resp.json()]

        assert cards() == ["open"]
        match = _propose(_occurrence(client, schedule["id"]), _feed("2493.60"))
        _confirm(client, match, difference_category=BONUS, keep_for_schedule=True)
        assert cards() == []

    def test_one_payment_has_nothing_to_keep(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, once=True, rrule=None)
        row = _feed("2493.60")
        match = _propose(_occurrence(client, schedule["id"]), row)
        found = _preview(client, row)["difference_placement"]
        assert found["can_change"] is True and found["can_keep"] is False
        resp = client.post(
            f"/matching/{match}/confirm",
            json={"difference_category": BONUS, "keep_for_schedule": True},
        )
        assert resp.status_code == 422, resp.text


def test_an_agent_names_the_category(
    seeded: None, client: TestClient, live_server: LiveServer
) -> None:
    operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
    assert operator.status_code == 201, operator.text
    schedule = _paycheck(client)
    row = _feed("2493.60")
    (matched,) = _mcp_call(
        live_server.url,
        operator.json()["token"],
        [
            (
                "match",
                {
                    "expected_id": _occurrence(client, schedule["id"]),
                    "posted_id": row,
                    "difference_category": BONUS,
                    "keep_for_schedule": True,
                },
            )
        ],
    )
    assert matched["state"] == "confirmed", matched
    assert _lines_of(client, row)[-1] == (BONUS, D("-6.40"))
    assert _rule(client, schedule) == ("category", BONUS)
