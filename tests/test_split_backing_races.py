"""A split_backing card decided twice at once (#627 release review L1).

A person's reject against the import's automatic attach, and against a
person's accept, of one card. Every backing writer locks the split row, then
its rows, then the card, and reads the card's decision only under that lock;
the automatic step takes each with SKIP LOCKED, so it never waits for a
person. Each race holds the first writer's transaction open, starts the
second on a thread, waits until Postgres reports it blocked on a lock or
done (an observed state, never a sleep: ``test_voids_races``), then commits
the first. The decision that committed first stands, and the row is attached
exactly when the card says accepted. Synthetic data only.
"""

import threading
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import purser.db
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_split_backing import (
    _account_line,
    _auto,
    _cards,
    _pay,
    _paycheck_split,
    _retirement_rows,
    _write_token,
)
from tests.test_splits_feed import RETIREMENT, _balance, _row
from tests.test_voids_races import DEADLINE_SECONDS, _blocked_on_a_lock_or_done

D = Decimal


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


def _open_card(harness: FeedHarness) -> tuple[str, str]:
    """A paycheck split with an unbacked [401k] line and its contribution
    offered as an open card (automatic attach off): (split id, card id)."""
    cid, split_id = _paycheck_split(harness, pay := _pay(), auto=False)
    _serve_accounts(
        harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
    )
    harness.sync(cid)
    (card,) = _cards(harness.client, "open")
    return split_id, str(card["id"])


def _token_id() -> uuid.UUID:
    with purser.db.get_sessionmaker()() as session:
        token = _write_token(session)
        session.commit()
        return uuid.UUID(str(token.id))


def _race(
    first: Callable[[Session], Any], second: Callable[[Session], Any]
) -> tuple[Any, dict[str, Any]]:
    """``first`` runs in a session left open; ``second`` starts on a thread
    and either blocks on a lock ``first`` holds or finishes; then ``first``
    commits. Returns what ``first`` returned and ``second``'s outcome
    (``blocked``, then ``result`` or ``error``)."""
    maker = purser.db.get_sessionmaker()
    a = maker()
    out: dict[str, Any] = {}
    done = threading.Event()

    def contender() -> None:
        with maker() as b:
            try:
                out["result"] = second(b)
                b.commit()
            except Exception as exc:  # the outcome is the test's assertion
                b.rollback()
                out["error"] = exc
            finally:
                done.set()

    try:
        result = first(a)
        a.flush()
        thread = threading.Thread(target=contender, daemon=True)
        thread.start()
        out["blocked"] = _blocked_on_a_lock_or_done(done)
        a.commit()
    finally:
        a.close()
    thread.join(DEADLINE_SECONDS)
    assert done.is_set(), "the second request never finished"
    return result, out


def _decide(card_id: str, decision: str, token_id: uuid.UUID) -> Callable[[Session], Any]:
    from purser import suggestions as suggestions_service
    from purser.models import ApiToken

    def run(session: Session) -> Any:
        token = session.get(ApiToken, token_id)
        return suggestions_service.decide(
            session, suggestion_id=uuid.UUID(card_id), decision=decision, token=token
        )

    return run


def _attach(session: Session) -> int:
    from purser import split_backing

    return split_backing.attach_arrivals(session)


def _status(client: TestClient, card_id: str) -> str:
    return str(next(c["status"] for c in _cards(client) if c["id"] == card_id))


def _attached(client: TestClient, split_id: str) -> bool:
    """Whether the contribution backs the line, checked against the ledger:
    attached, the 401(k) counts the money once; not, the line's leg and the
    row each count."""
    line = _account_line(client, split_id)
    balance = _balance(client, RETIREMENT)
    if line["unbacked"]:
        assert balance == D("1200.00") and len(_retirement_rows(client)) == 1
        return False
    assert balance == D("600.00") and _retirement_rows(client) == []
    return True


class TestRejectAgainstTheAutomaticStep:
    def test_a_reject_in_progress_keeps_the_step_off_the_card(self, harness: FeedHarness) -> None:
        """The person's reject holds the card; the import's automatic step
        reaches it, skips it without waiting, and attaches nothing. The
        reject stands and the row stays its own."""
        split_id, card_id = _open_card(harness)
        token_id = _token_id()
        _auto(harness.client)
        _, out = _race(_decide(card_id, "reject", token_id), _attach)
        assert "error" not in out, out.get("error")
        assert out["blocked"] is False  # the step never waits for a person
        assert out["result"] == 0
        assert _status(harness.client, card_id) == "rejected"
        assert _attached(harness.client, split_id) is False

    def test_an_attach_in_progress_makes_a_reject_wait_and_refuses_it(
        self, harness: FeedHarness
    ) -> None:
        """The automatic step holds the split, the row and the card; the
        person's reject waits for the card, then reads it accepted and is
        refused. Undo is the way back, and it still works."""
        from purser import suggestions as suggestions_service

        split_id, card_id = _open_card(harness)
        token_id = _token_id()
        _auto(harness.client)
        attached, out = _race(_attach, _decide(card_id, "reject", token_id))
        assert attached == 1
        assert out["blocked"] is True
        assert isinstance(out.get("error"), suggestions_service.SuggestionError), out
        assert "already accepted" in str(out["error"])
        assert _status(harness.client, card_id) == "accepted"
        assert _attached(harness.client, split_id) is True
        resp = harness.client.post(f"/suggestions/{card_id}/undo")
        assert resp.status_code == 200, resp.text
        assert _attached(harness.client, split_id) is False


class TestAcceptAgainstReject:
    def test_an_accept_in_progress_makes_a_reject_wait_and_refuses_it(
        self, harness: FeedHarness
    ) -> None:
        from purser import suggestions as suggestions_service

        split_id, card_id = _open_card(harness)
        token_id = _token_id()
        _, out = _race(_decide(card_id, "accept", token_id), _decide(card_id, "reject", token_id))
        assert out["blocked"] is True
        assert isinstance(out.get("error"), suggestions_service.SuggestionError), out
        assert "already accepted" in str(out["error"])
        assert _status(harness.client, card_id) == "accepted"
        assert _attached(harness.client, split_id) is True

    def test_a_reject_in_progress_makes_an_accept_wait_and_refuses_it(
        self, harness: FeedHarness
    ) -> None:
        """The reject committed first stands: the accept, which waited for
        the card after taking the split and the row, attaches nothing."""
        from purser import suggestions as suggestions_service

        split_id, card_id = _open_card(harness)
        token_id = _token_id()
        _, out = _race(_decide(card_id, "reject", token_id), _decide(card_id, "accept", token_id))
        assert out["blocked"] is True
        assert isinstance(out.get("error"), suggestions_service.SuggestionError), out
        assert "already rejected" in str(out["error"])
        assert _status(harness.client, card_id) == "rejected"
        assert _attached(harness.client, split_id) is False
