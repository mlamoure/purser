# ruff: noqa: F401, F811  (pytest fixtures re-exported from sibling modules)
"""One rule says what is an estimate (#1901, decision 504): a payment's own
known amount first, then its schedule. The register, the forecast, Bills &
income and Needs attention all read it, and no mark changes a figure.
Synthetic data only.
"""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.conftest import today
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call, live_server
from tests.test_schedules import seeded, with_card
from tests.test_statement_cycle import (
    _close_day,
    _last_close,
    _payment_schedule,
    _set_close_day,
    _upcoming,
    card_history,
)

CHECKING = "assets.checking"
_MONTHLY = "FREQ=MONTHLY"


def _schedule(client: TestClient, kind: str = "estimated", **extra: Any) -> str:
    body = {
        "name": "Example electric",
        "account": CHECKING,
        "category": "expenses.housing",
        "rrule": "FREQ=WEEKLY",
        "dtstart": (today() + timedelta(days=1)).isoformat(),
        "amount": "-100",
        "amount_type": kind,
        "autopost_policy": "wait_for_match",
        **({"estimate_basis": "rolling_avg_3"} if kind == "estimated" else {}),
        **extra,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _instances(client: TestClient, sid: str) -> list[dict[str, Any]]:
    return list(client.get(f"/schedules/{sid}").json()["instances"])


def _note(state: str, **extra: Any) -> dict[str, Any]:
    return {
        "state": state,
        "source": "invoice",
        "as_of": today().isoformat(),
        "note": "Example bill",
        **extra,
    }


def _certainty(client: TestClient, tx: str, **body: Any) -> None:
    resp = client.patch(f"/schedules/instances/{tx}/certainty", json=body)
    assert resp.status_code == 200, resp.text


def _edit(client: TestClient, tx: str, **body: Any) -> None:
    resp = client.patch(f"/transactions/{tx}", json=body)
    assert resp.status_code == 200, resp.text


def _register(client: TestClient, tx: str, **params: Any) -> bool | None:
    page = client.get(
        "/transactions",
        params={"status": ["expected", "pending", "posted"], "limit": 100, **params},
    )
    assert page.status_code == 200, page.text
    return next(t["amount_estimated"] for t in page.json()["items"] if t["id"] == tx)


def _marked(client: TestClient, sid: str, tx: str) -> bool:
    """The mark, the same in every place that shows this payment."""
    seen = {
        "certainty": client.get(f"/schedules/instances/{tx}/certainty").json()["amount_estimated"],
        "row": _register(client, tx),
        "account's register": _register(client, tx, account=CHECKING),
        "detail": client.get(f"/transactions/{tx}").json()["amount_estimated"],
        "schedule": next(i for i in _instances(client, sid) if i["transaction_id"] == tx)[
            "certainty"
        ]["amount_estimated"],
        "forecast": next(
            e["certainty"]["amount_estimated"]
            for d in client.get("/forecast", params={"account": CHECKING, "days": 90}).json()[
                "days"
            ]
            for e in d["events"]
            if e["transaction_id"] == tx
        ),
    }
    assert len(set(seen.values())) == 1, seen
    return bool(seen["row"])


def _nothing(client: TestClient, sid: str, tx: str) -> None: ...


def _estimated_note(client: TestClient, sid: str, tx: str) -> None:
    _certainty(client, tx, amount=_note("estimated"))


def _bill(client: TestClient, sid: str, tx: str) -> None:
    _certainty(client, tx, amount=_note("confirmed"))


def _bill_then_new_amount(client: TestClient, sid: str, tx: str) -> None:
    _certainty(client, tx, amount=_note("confirmed", value="-100"))
    from purser import db
    from purser.models import Posting, Transaction

    # The rule holds a confirmed amount, so only another writer moves it.
    with db.get_sessionmaker()() as session:
        row = session.get(Transaction, tx)
        assert row is not None
        for posting in row.postings:
            posting.amount = Decimal(posting.amount) * 2
        session.commit()


def _set_amount(client: TestClient, sid: str, tx: str) -> None:
    _edit(client, tx, amount="-130")


def _set_then_noted(client: TestClient, sid: str, tx: str) -> None:
    _edit(client, tx, amount="-130")
    _certainty(client, tx, amount=_note("estimated"))


def _set_then_cleared(client: TestClient, sid: str, tx: str) -> None:
    _edit(client, tx, amount="-130")
    _certainty(client, tx, clear=["amount"])


def _set_then_reset(client: TestClient, sid: str, tx: str) -> None:
    _edit(client, tx, amount="-130")
    assert client.post(f"/transactions/{tx}/reset-instance").status_code == 200


def _moved_date(client: TestClient, sid: str, tx: str) -> None:
    _edit(client, tx, date=(today() + timedelta(days=2)).isoformat())


@pytest.mark.parametrize(
    "kind,act,marked",
    [
        ("fixed", _nothing, False),
        ("fixed", _estimated_note, False),
        ("fixed", _bill_then_new_amount, False),
        ("estimated", _nothing, True),
        ("estimated", _estimated_note, True),
        ("estimated", _bill, False),
        ("estimated", _bill_then_new_amount, True),
        ("estimated", _set_amount, False),
        ("estimated", _set_then_noted, False),
        ("estimated", _set_then_cleared, False),
        ("estimated", _set_then_reset, True),
        ("estimated", _moved_date, True),
    ],
)
def test_the_mark(
    seeded: None,
    client: TestClient,
    kind: str,
    act: Callable[[TestClient, str, str], None],
    marked: bool,
) -> None:
    sid = _schedule(client, kind)
    first, second = _instances(client, sid)[:2]
    act(client, sid, first["transaction_id"])
    assert _marked(client, sid, first["transaction_id"]) is marked
    # The next payment is the schedule's own.
    assert _marked(client, sid, second["transaction_id"]) is (kind == "estimated")


def test_a_note_moves_no_figure(seeded: None, client: TestClient) -> None:
    def figures() -> list[Any]:
        days = client.get("/forecast", params={"account": CHECKING, "days": 90}).json()["days"]
        return [
            (d["date"], d["balance"], [(e["amount"], e["basis"]) for e in d["events"]])
            for d in days
        ]

    sid = _schedule(client, "fixed")
    _schedule(client, name="Example water", payee="Example water")
    before = figures()
    _certainty(client, _instances(client, sid)[0]["transaction_id"], amount=_note("estimated"))
    assert figures() == before


def test_a_recorded_minimum_due_is_known(card_history: dict[str, Any], client: TestClient) -> None:
    """The statement sets the payment to its minimum due, not its balance."""
    _set_close_day(client, _close_day())
    sid = _payment_schedule(client, payment_amount="minimum_due", amount="-40.00")
    first, second = _upcoming(client, sid)[:2]
    resp = client.post(
        "/schedules/statement-balance",
        json={
            "transaction_id": first["transaction_id"],
            "statement_balance": "300.00",
            "minimum_due": "35.00",
        },
    )
    assert resp.status_code == 200, resp.text
    assert _register(client, first["transaction_id"]) is False
    assert _register(client, first["transaction_id"], account="liabilities.card") is False
    # A minimum due a person typed is known too.
    assert _register(client, second["transaction_id"]) is False


def _card_payment(client: TestClient, **choice: str) -> str:
    """A monthly payment of the card, due twenty days after it closes."""
    due = _last_close() + timedelta(days=20)
    resp = client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "counterparty_account": "liabilities.card",
            "rrule": f"FREQ=MONTHLY;BYMONTHDAY={min(due.day, 28)}",
            "dtstart": (due - timedelta(days=62)).isoformat(),
            **choice,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


@pytest.mark.parametrize(
    "amount_from,body,marks",
    [
        ("statement_balance", {}, [False, True]),  # closed, then still open
        ("minimum_due", {"amount": "35.00"}, [False, False]),
        ("minimum_due", {}, [True, True]),
        ("current_balance", {}, [True, True]),
        ("fixed", {"amount": "25.00"}, [False, False]),
    ],
)
def test_a_card_payment_is_marked_as_its_form_says(
    card_history: dict[str, Any],
    client: TestClient,
    amount_from: str,
    body: dict[str, str],
    marks: list[bool],
) -> None:
    """The form's next payments and every place that shows the saved ones say
    the same: one place decides what a schedule's amount is (#1900)."""
    _set_close_day(client, _close_day())
    sid = _card_payment(client, amount_from=amount_from, **body)
    rows = _upcoming(client, sid)[:2]
    assert [_marked(client, sid, r["transaction_id"]) for r in rows] == marks
    form = client.post(
        "/schedules/next-payments",
        json={
            "account": CHECKING,
            "counterparty_account": "liabilities.card",
            "schedule_id": sid,
            "rrule": client.get(f"/schedules/{sid}").json()["rrule"],
            "amount_from": amount_from,
            **body,
        },
    )
    assert form.status_code == 200, form.text
    shown = {p["date"]: p["amount_estimated"] for p in form.json()["payments"]}
    assert [shown[r["date"]] for r in rows] == marks


def test_an_entered_payment_is_marked_until_someone_sets_it(
    seeded: None, client: TestClient
) -> None:
    """Entered in the register and waiting for the bank, the amount is still
    the schedule's estimate. Typing another makes it known."""
    sid = _schedule(client, dtstart=today().isoformat())
    tx = _instances(client, sid)[0]["transaction_id"]
    assert client.post(f"/expected/{tx}/enter").status_code == 200
    row = client.get(f"/transactions/{tx}").json()
    assert (row["status"], row["amount_estimated"]) == ("pending", True)
    assert _register(client, tx, account=CHECKING) is True
    _edit(client, tx, amount="-130", account=CHECKING)
    assert _register(client, tx, account=CHECKING) is False
    row = client.get(f"/transactions/{tx}").json()
    assert (row["status"], Decimal(row["amount"])) == ("pending", Decimal("-130"))


def test_rows_no_schedule_waits_for_have_no_mark(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    sid = _schedule(client, dtstart=today().isoformat())
    planned = _instances(client, sid)[0]["transaction_id"]
    bank = _imported(client, migrated_engine, CHECKING, "-104", today(), payee="Example electric")
    typed = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.housing",
            "amount": "-12",
            "date": (today() + timedelta(days=3)).isoformat(),
            "status": "expected",
        },
    )
    assert typed.status_code == 201, typed.text
    assert _register(client, typed.json()["id"]) is None
    assert _register(client, bank) is None
    matched = client.post("/matching/match", json={"expected_id": planned, "posted_id": bank})
    assert matched.status_code == 200, matched.text
    assert _register(client, bank) is None
    assert client.get(f"/transactions/{planned}").json()["amount_estimated"] is None


def test_a_date_is_an_estimate_only_when_timing_varies(seeded: None, client: TestClient) -> None:
    plain = _schedule(client, "fixed", date_type="estimated")
    first = _instances(client, plain)[0]["certainty"]
    assert (first["date_estimated"], first["amount_estimated"]) == (False, False)
    assert client.get(f"/schedules/{plain}").json()["date_type"] == "estimated"

    varies = _schedule(client, "fixed", name="Example coffee", timing_varies=True)
    tx = _instances(client, varies)[0]["transaction_id"]
    certainty = f"/schedules/instances/{tx}/certainty"
    assert client.get(certainty).json()["date_estimated"] is True
    assert client.get(certainty).json()["amount_estimated"] is False
    listed = {s["id"]: s["next_due_estimated"] for s in client.get("/schedules").json()}
    assert listed == {plain: False, varies: True}
    _edit(client, tx, date=(today() + timedelta(days=2)).isoformat())
    assert client.get(certainty).json()["date_estimated"] is False
    assert client.get(f"/schedules/{varies}").json()["next_due_estimated"] is False


def test_needs_attention_marks_only_an_estimated_amount(
    seeded: None, client: TestClient, migrated_engine: Engine, live_server: LiveServer
) -> None:
    """A fixed amount on an estimated date had the amount's mark."""
    for kind, payee in (("fixed", "Example rent"), ("estimated", "Example electric")):
        _schedule(client, kind, name=payee, payee=payee, date_type="estimated", rrule=_MONTHLY)
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE transactions SET date = date - 12 WHERE occurrence_date = :d"),
            {"d": today() + timedelta(days=1)},
        )
    rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    late = {r["payee"]: (r["amount_estimated"], r["date_estimated"]) for r in rows if r["late"]}
    assert late == {"Example rent": (False, False), "Example electric": (True, False)}

    token = client.post("/tokens", json={"name": "Example agent", "scopes": ["read"]}).json()[
        "token"
    ]
    (shown,) = _mcp_call(
        live_server.url, token, [("needs_attention", {"kind": "late_bills", "limit": 10})]
    )
    marks = {i["payee"]: i.get("estimated") for g in shown["groups"] for i in g["items"]}
    assert marks == {"Example rent": None, "Example electric": True}


def test_mcp_sends_the_mark_only_when_it_is_one(
    seeded: None, client: TestClient, live_server: LiveServer
) -> None:
    _schedule(client, "fixed", name="Example rent", payee="Example rent")
    _schedule(client, name="Example electric", payee="Example electric")
    token = client.post("/tokens", json={"name": "Example agent", "scopes": ["read"]}).json()[
        "token"
    ]
    (found,) = _mcp_call(
        live_server.url, token, [("search_transactions", {"status": ["expected"], "limit": 50})]
    )
    marks = {i["payee"]: i.get("amount_estimated", "absent") for i in found["items"]}
    assert marks == {"Example rent": "absent", "Example electric": True}


def test_a_page_reads_each_card_once(
    card_history: dict[str, Any], client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser import cycles

    _set_close_day(client, _close_day())
    sid = _card_payment(client, amount_from="statement_balance")
    assert len(_upcoming(client, sid)) > 1
    plans: list[object] = []
    plan_schedule = cycles.plan_schedule

    def counted(*args: Any, **kwargs: Any) -> Any:
        plans.append(args)
        return plan_schedule(*args, **kwargs)

    monkeypatch.setattr(cycles, "plan_schedule", counted)
    page = client.get("/transactions", params={"status": ["expected"], "limit": 100})
    assert sum(t["amount_estimated"] is not None for t in page.json()["items"]) > 1
    assert len(plans) == 1
