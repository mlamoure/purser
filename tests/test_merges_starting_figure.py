"""A split entry dated before an account's starting figure (#1042 A6).

A paycheck split written months after the fact puts an ``[Account]`` line
(a split entry) on a destination whose feed started later: an HSA whose
starting balance from the bank begins on the horizon. The starting figure already
counts that money (the bank's balance includes it), so the entry is older
history the figure gives way to (``reseat``), never a second count.

The repro that shaped A6: before #1042 the split write did not reseat, so the
destination read the entry twice until the next sync's ``reseat_all``. The
fix is that split writes, un-splits and merges reseat every destination they
touch.

Synthetic data only.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from purser import ledger, splits, starting_balance
from purser.core import ledger as core
from purser.models import ApiToken, User
from tests.conftest import today
from tests.test_starting_balance import _at, _fed, _row

D = Decimal


def _token(session: Session) -> ApiToken:
    suffix = uuid.uuid4().hex[:10]
    user = User(email=f"user_{suffix}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id, name=f"tok_{suffix}", token_hash=uuid.uuid4().hex, scopes=["write"]
    )
    session.add(token)
    session.flush()
    return token


def _paycheck(session: Session, days_ago: int) -> tuple[object, object]:
    """A checking account with one imported paycheck of 700.00, and the
    income category for its split."""
    checking, _ = _fed(session, bank_balance=None, rows=[])
    salary = ledger.ensure_category_path(
        session, f"income.salary_{uuid.uuid4().hex[:6]}", actor_token_id=None
    )
    pay = _row(session, checking, salary, D("700.00"), today() - timedelta(days=days_ago))
    return pay, salary


def _split_into(session: Session, pay: object, salary: object, target: object) -> None:
    token = _token(session)
    splits.split_transaction(
        session,
        tx_id=pay.id,  # type: ignore[attr-defined]
        lines=[
            splits.LineInput(str(salary.path), D("800.00")),  # type: ignore[attr-defined]
            splits.LineInput(f"[{target.path}]", D("-100.00")),  # type: ignore[attr-defined]
        ],
        token=token,
    )


class TestStartingBalance:
    def test_an_entry_before_the_horizon_is_covered_at_once(self, db_session: Session) -> None:
        # The HSA's feed starts 190 days ago; the bank reports 5,000.00.
        hsa, _cat = _fed(
            db_session,
            bank_balance="5000.00",
            rows=[(190, D("200.00"), core.Status.POSTED), (30, D("200.00"), core.Status.POSTED)],
            type_="savings",
        )
        starting_balance.set_from_bank(db_session, account_id=hsa.id, actor_token_id=None)
        assert _at(db_session, hsa, today()) == D("5000.00")
        # A January paycheck split later, its [HSA] line dated 330 days ago.
        pay, salary = _paycheck(db_session, 330)
        _split_into(db_session, pay, salary, hsa)
        # Counted once: the starting balance gave way to the entry at the
        # split write, so every day from the horizon on still reads the bank.
        assert _at(db_session, hsa, today()) == D("5000.00")
        assert _at(db_session, hsa, today() - timedelta(days=190)) == D("4800.00")
        # The entry shows the money flowing in before the horizon: the
        # starting entry moved to the day before it and shrank by its sum.
        assert _at(db_session, hsa, today() - timedelta(days=331)) == D("4500.00")
        assert _at(db_session, hsa, today() - timedelta(days=330)) == D("4600.00")
