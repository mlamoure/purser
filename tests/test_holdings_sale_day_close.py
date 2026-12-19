"""A hand-tracked position that sells out on a day with a new close (#1376):
the holding's last day is valued at that day's close, not the last stored
one. QSEC: 100 shares, the last stored close 100 three days before the
sale, 105 on the sale day; however the shares leave (a sale with cash, a
sale with no cash, a transfer out, a recount to 0), the holding gains 500.
The other Performance tests put the close before the sale day.

Synthetic symbol and amounts; Decimal (as strings) throughout.
"""

from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from purser.investments import performance as figures_of
from tests.test_performance_flows import _account, _ago, _close, _event, _position, _transfer

D = Decimal
SALE = 5  # days ago


@pytest.mark.parametrize("how", ["sell_cash", "sell_none", "transfer_out", "recount"])
def test_the_sale_day_is_valued_at_its_close(clean_db: None, db_session: Session, how: str) -> None:
    session = db_session
    checking = _account(session, "Checking", "checking")
    from tests.test_performance_flows import _flat

    _flat(session, checking, "income.salary", "100000", _ago(120))
    account = _account(session, "A")
    _transfer(session, checking, account, "20000", _ago(100))
    _close(session, "QSEC", "100", _ago(SALE + 3))
    position = _position(session, account, "QSEC", "100", _ago(SALE + 3))
    _close(session, "QSEC", "105", _ago(SALE))
    if how == "sell_cash":
        _event(session, position, "sell", "100", _ago(SALE), price=D(105), proceeds_to="cash")
    elif how == "sell_none":
        _event(session, position, "sell", "100", _ago(SALE), price=D(105), proceeds_to="none")
    elif how == "transfer_out":
        _event(session, position, "transfer_out", "100", _ago(SALE))
    else:
        _event(session, position, "set_quantity", "0", _ago(SALE))
    session.commit()
    period = {"start": _ago(SALE + 2), "end": _ago(SALE - 1)}
    own = figures_of.compute(
        session, benchmarks=[], symbol="QSEC", account_id=account.id, period=None, **period
    )
    assert own.holding is not None
    assert own.holding.gain_on_it == D(500)
    result = figures_of.compute(
        session, benchmarks=[], breakdown="holding", account_id=account.id, period=None, **period
    )
    rows = {r.key: r for r in result.rows}
    assert rows["QSEC"].gain == D(500)
