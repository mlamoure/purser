# ruff: noqa: F401, F811  (pytest fixtures re-exported from sibling modules)
"""Where an amount comes from, in the same words everywhere (#1901, decision
508): the register, the forecast, the occurrences, Needs attention and the
Bills & income list's next amount. Synthetic data only.
"""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select, text

from purser.core import amounts
from tests.conftest import today
from tests.test_estimate_mark import CHECKING, _certainty, _edit, _instances, _note, _schedule
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call, live_server
from tests.test_schedules import seeded, with_card
from tests.test_statement_cycle import (
    CARD,
    _close_day,
    _last_close,
    _payment_schedule,
    _set_close_day,
    _upcoming,
    card_history,
)

Said = tuple[bool | None, str | None]


def _closed() -> str:
    return f"closed {amounts.day(_last_close(), today())}"


def _row(client: TestClient, tx: str, **params: Any) -> dict[str, Any]:
    status = ["expected", "pending", "posted"]
    page = client.get("/transactions", params={"status": status, "limit": 100, **params})
    assert page.status_code == 200, page.text
    return dict(next(t for t in page.json()["items"] if t["id"] == tx))


def _said(client: TestClient, sid: str, tx: str) -> Said:
    """The mark and the words, the same in every place that shows the payment."""
    certainty = client.get(f"/schedules/instances/{tx}/certainty").json()
    occurrence = next(i for i in _instances(client, sid) if i["transaction_id"] == tx)
    forecast = client.get("/forecast", params={"account": CHECKING, "days": 90}).json()
    event_ = next(e for d in forecast["days"] for e in d["events"] if e["transaction_id"] == tx)
    unmatched = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    seen = {
        place: (found["amount_estimated"], found["amount_source"])
        for place, found in {
            "certainty": certainty,
            "occurrence": occurrence["certainty"],
            "forecast": event_["certainty"],
            "row": _row(client, tx),
            "register": _row(client, tx, account=CHECKING),
            "detail": client.get(f"/transactions/{tx}").json(),
            "unmatched": next(u for u in unmatched if u["transaction_id"] == tx),
        }.items()
    }
    assert len(set(seen.values())) == 1, seen
    return seen["row"]


def _next(client: TestClient, sid: str) -> tuple[str | None, bool, str | None]:
    listed = next(s for s in client.get("/schedules").json() if s["id"] == sid)
    detail = client.get(f"/schedules/{sid}").json()
    keys = ("next_amount", "next_amount_estimated", "next_amount_source")
    assert [listed[k] for k in keys] == [detail[k] for k in keys]
    return listed[keys[0]], listed[keys[1]], listed[keys[2]]


def _paid(client: TestClient, engine: Engine, sid: str, *paid: str) -> None:
    for amount in paid:
        planned = _instances(client, sid)[0]["transaction_id"]
        bank = _imported(client, engine, CHECKING, amount, today(), payee="Example electric")
        resp = client.post("/matching/match", json={"expected_id": planned, "posted_id": bank})
        assert resp.status_code == 200, resp.text
    # The daily pass moves the planned rows to the new average.
    assert client.post("/schedules/materialize").is_success


def test_a_bill_says_where_its_amount_comes_from(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    fixed = _schedule(client, "fixed", name="Example rent", payee="Example rent")
    sid = _schedule(client)
    first = _instances(client, fixed)[0]["transaction_id"]
    assert _said(client, fixed, first) == (False, "Fixed amount")
    tx = _instances(client, sid)[0]["transaction_id"]
    assert _said(client, sid, tx) == (True, "Amount until there are past payments")

    _paid(client, migrated_engine, sid, "-110.00", "-130.00")
    tx, other = [i["transaction_id"] for i in _instances(client, sid)[:2]]
    assert _said(client, sid, tx) == (True, "Average of the last 2 payments")
    _certainty(client, tx, amount=_note("estimated"))
    assert _said(client, sid, tx) == (True, "Average of the last 2 payments")
    _edit(client, tx, amount="-125")
    assert _said(client, sid, tx) == (False, "Set for this payment")
    assert _said(client, sid, other) == (True, "Average of the last 2 payments")


def test_the_list_shows_the_next_payment_not_the_first_amount(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    sid = _schedule(client)
    _paid(client, migrated_engine, sid, "-110.00", "-130.00")
    assert client.get(f"/schedules/{sid}").json()["amount"] == "-100.0000"
    amount, estimated, source = _next(client, sid)
    assert (Decimal(amount or 0), estimated, source) == (
        Decimal("-120"),
        True,
        "Average of the last 2 payments",
    )
    _edit(client, _instances(client, sid)[0]["transaction_id"], amount="-125")
    amount, estimated, source = _next(client, sid)
    assert (Decimal(amount or 0), estimated, source) == (
        Decimal("-125"),
        False,
        "Set for this payment",
    )
    assert client.post(f"/schedules/{sid}/pause").status_code == 200
    assert client.get(f"/schedules/{sid}").json()["next_amount_source"] is None


def test_a_card_payment_is_known_once_its_statement_closed(
    card_history: dict[str, Any], client: TestClient
) -> None:
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, payment_amount="statement_balance")
    first, second = [i["transaction_id"] for i in _upcoming(client, sid)[:2]]
    marked, words = _said(client, sid, first)
    # The 20.00 refund since the close is in the words, as it is in the amount.
    assert (marked, words) == (
        False,
        f"Statement of 300.00 {_closed()}, less 20.00 paid or credited since",
    )
    marked, words = _said(client, sid, second)
    assert marked is True and words is not None and "charged so far" in words
    row = _row(client, first, account=CARD)
    assert (row["amount_estimated"], row["amount"]) == (False, "280.0000")
    amount, estimated, source = _next(client, sid)
    assert (Decimal(amount or 0), estimated) == (Decimal("-280"), False)
    assert source is not None and source.startswith("Statement of 300.00")


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        ({"payment_amount": "minimum_due", "amount": "-40.00"}, "The minimum due you typed"),
        ({"payment_amount": "fixed", "amount": "-45.00"}, "Fixed amount"),
    ],
)
def test_a_typed_card_payment_is_known(
    card_history: dict[str, Any], client: TestClient, extra: dict[str, str], said: str
) -> None:
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, **extra)
    tx = _upcoming(client, sid)[0]["transaction_id"]
    assert _said(client, sid, tx) == (False, said)


def _stored(tx: str, amount: str) -> None:
    from purser import db
    from purser.models import Transaction

    with db.get_sessionmaker()() as session:
        row = session.get(Transaction, tx)
        assert row is not None
        for posting in row.postings:
            posting.amount = Decimal(amount) * (1 if Decimal(posting.amount) > 0 else -1)
        session.commit()


def test_an_amount_behind_its_figure_gets_the_words_without_money(
    card_history: dict[str, Any], client: TestClient
) -> None:
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, payment_amount="statement_balance")
    first, second = [i["transaction_id"] for i in _upcoming(client, sid)[:2]]
    # Before the daily pass: the rows hold what was worked out yesterday.
    _stored(first, "271.00")
    _stored(second, "141.00")
    assert _said(client, sid, first) == (True, f"Statement {_closed()}")
    marked, words = _said(client, sid, second)
    assert marked is True and words is not None and words.startswith("Charged so far")


def test_a_recorded_statement_says_so(card_history: dict[str, Any], client: TestClient) -> None:
    sid = _payment_schedule(client, payment_amount="statement_balance")
    _set_close_day(client, _close_day())
    tx = _upcoming(client, sid)[0]["transaction_id"]
    resp = client.post(
        "/schedules/statement-balance",
        json={"transaction_id": tx, "statement_balance": "310.00"},
    )
    assert resp.status_code == 200, resp.text
    assert _said(client, sid, tx) == (False, "From the recorded statement")


def test_an_entered_payment_keeps_what_the_schedule_said(
    card_history: dict[str, Any], client: TestClient
) -> None:
    """Once entered it is in the balance, so the schedule's figure for that
    day is another one."""
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, payment_amount="statement_balance")
    tx = _upcoming(client, sid)[0]["transaction_id"]
    before = _said(client, sid, tx)
    assert before[0] is False
    assert client.post(f"/expected/{tx}/enter").status_code == 200
    row = _row(client, tx, account=CHECKING)
    assert (row["status"], row["amount_estimated"], row["amount_source"]) == ("pending", *before)
    _edit(client, tx, amount="-290", account=CHECKING)
    row = _row(client, tx, account=CHECKING)
    assert (row["amount_estimated"], row["amount_source"]) == (False, "Set for this payment")


def test_a_match_card_says_it(seeded: None, client: TestClient, migrated_engine: Engine) -> None:
    from tests.test_amount_match import _bank, _due, _open_cards, _run
    from tests.test_amount_match import _schedule as _matched

    schedule = _matched(client, category="expenses.housing")
    _bank(client, migrated_engine, "-195.00", _due(client, schedule["id"]) + timedelta(days=1))
    assert _run(client)["proposed"] == 1
    (card,) = _open_cards(client)
    draft = card["draft"]
    assert (draft["amount_estimated"], draft["amount_source"]) == (
        True,
        "Amount until there are past payments",
    )


def test_the_words_are_withheld_with_the_amounts(
    card_history: dict[str, Any], client: TestClient, live_server: LiveServer
) -> None:
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, payment_amount="statement_balance")
    tx = _upcoming(client, sid)[0]["transaction_id"]
    reads = [
        "/transactions?status=expected",
        f"/transactions/{tx}",
        "/schedules",
        f"/schedules/{sid}",
        f"/schedules/instances/{tx}/certainty",
        f"/forecast?account={CHECKING}&days=90",
        "/matching/unmatched?direction=expected",
    ]
    for path in reads:
        assert "300.00" in client.get(path).text, path
        kept = client.get(path, params={"withhold": "amount"} | _query(path))
        assert kept.status_code == 200, kept.text
        assert "charged so far" not in kept.text and "300.00" not in kept.text, path


def _query(path: str) -> dict[str, str]:
    return dict(p.split("=") for p in path.partition("?")[2].split("&") if p)


def test_agents_get_the_words_only_for_an_estimate(
    seeded: None, client: TestClient, live_server: LiveServer
) -> None:
    _schedule(client, "fixed", name="Example rent", payee="Example rent")
    _schedule(client, name="Example electric", payee="Example electric")
    token = client.post("/tokens", json={"name": "Example agent", "scopes": ["read"]}).json()
    (found,) = _mcp_call(
        live_server.url,
        token["token"],
        [("search_transactions", {"status": ["expected"], "limit": 50})],
    )
    said = {i["payee"]: i.get("amount_source") for i in found["items"]}
    assert said == {
        "Example rent": None,
        "Example electric": "Amount until there are past payments",
    }


def test_a_page_reads_each_schedule_once(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The reads grow with the schedules on a page, never with its rows."""
    from purser import db, occurrences
    from purser.models import Transaction

    for n in range(6):
        sid = _schedule(client, name=f"Example {n}", payee=f"Example {n}")
        _edit(client, _instances(client, sid)[0]["transaction_id"], amount="-130")
    with db.get_sessionmaker()() as session:
        rows = list(
            session.scalars(
                select(Transaction)
                .where(Transaction.status == "expected")
                .order_by(Transaction.date.desc())
            )
        )
        for row in rows:
            assert row.postings
        one_each = list({row.schedule_id: row for row in rows}.values())
        assert (len(one_each), len(rows) > 30) == (6, True)
        reads: list[int] = []
        for page in (one_each, rows):
            statements: list[str] = []
            listen = lambda *args, seen=statements: seen.append(args[2])  # noqa: E731
            event.listen(session.get_bind(), "before_cursor_execute", listen)
            try:
                answers = occurrences.amount_answers(session, page)
            finally:
                event.remove(session.get_bind(), "before_cursor_execute", listen)
            reads.append(len(statements))
    assert sum(not estimated for estimated, _ in answers.values()) == 6
    assert reads[0] == reads[1] <= 3 + 2 * 6, reads
