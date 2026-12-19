"""A fetch's holdings are the ledger day's (#1465, decision 402).

West of UTC, a sync in the household's evening is already the next UTC
day. Its holdings were stored under that UTC day while the true-up levelled
the cash on the evening's day, so the account showed tonight's cash plus the
previous evening's holdings, off by a day's price move after every sync.
Holdings and the true-up are dated by the fetch's ledger day, so after each
sync the account's value equals the broker's balance. Synthetic data only.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.orm import Session

from purser import appsettings, clock, networth
from purser.feed import importer, trueup
from tests.conftest import PinnedClock
from tests.test_brokerage_trades import _deposit, _feed_broker, _fetch


def _sf(balance: str, value: str, measured: datetime) -> dict[str, Any]:
    return {
        "id": "BRK-1",
        "balance": balance,
        "balance-date": int(measured.timestamp()),
        "holdings": [{"symbol": "S0", "shares": "10", "market_value": value}],
    }


# Two evening syncs in New York (EDT, UTC-4): each fetch and the broker's
# balance instant fall after midnight UTC, on the next UTC day.
def _utc(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 3, day, hour, minute, tzinfo=UTC)


# Two evening syncs (in New York, EDT, UTC-4, after midnight UTC). The broker
# measured its balance either at the market's close (before midnight UTC) or
# just before the sync (after it, so on the next UTC day too).
SYNCS = (_utc(10, 0, 33), _utc(11, 0, 37))
MEASURED = {
    "at_the_close": (_utc(9, 20, 0), _utc(10, 20, 0)),
    "before_the_sync": (_utc(10, 0, 5), _utc(11, 0, 10)),
}
FIGURES = (("1500.00", "1000.00"), ("1400.00", "900.00"))  # broker balance, holdings


@pytest.mark.parametrize("measured", sorted(MEASURED))
@pytest.mark.parametrize("zone", ["America/New_York", "UTC"])
def test_after_each_evening_sync_the_account_equals_the_broker(
    clean_db: None, db_session: Session, pinned_clock: PinnedClock, zone: str, measured: str
) -> None:
    pinned_clock.set(SYNCS[0])
    appsettings.set_values(db_session, {"timezone": zone}, actor_token_id=None)
    db_session.commit()
    appsettings.invalidate()
    account, connection = _feed_broker(db_session)
    _deposit(db_session, account, "600.00", clock.ledger_today() - timedelta(days=5))
    for fetched_at, at, (balance, value) in zip(SYNCS, MEASURED[measured], FIGURES, strict=True):
        pinned_clock.set(fetched_at + timedelta(minutes=5))
        raw = _fetch(db_session, connection, fetched_at=fetched_at)
        sf = _sf(balance, value, at)
        importer._import_holdings(db_session, raw, sf, account)
        out = trueup.true_up(
            db_session, account=account, sf_account=sf, raw_fetch=raw, stale_days=4
        )
        assert out.status in (trueup.ADJUSTED, trueup.IN_STEP)
        db_session.commit()
        today = clock.ledger_today()
        assert today == clock.ledger_date(fetched_at)
        held = networth.holdings_set_on(db_session, account.id, today)
        assert [(h.as_of, h.market_value) for h in held] == [(today, Decimal(value))]
        shown, method, _ = networth.account_balance_at(db_session, account, today)
        assert method == "postings+holdings"
        assert shown == Decimal(balance)
        listed = networth.reported_balances(db_session, [account.id])[account.id]
        assert listed.balance == Decimal(balance)


def test_a_balance_measured_in_the_evening_is_that_days(
    clean_db: None, db_session: Session
) -> None:
    """The band, feed health and the inventory read a balance's day as the
    household's; the drift gate keeps the UTC date of imported rows."""
    from purser.feed import drift

    appsettings.set_values(db_session, {"timezone": "America/New_York"}, actor_token_id=None)
    db_session.commit()
    appsettings.invalidate()
    evening = int(_utc(11, 0, 10).timestamp())  # Mar 10, 20:10 in New York
    assert drift.balance_day(evening) == date(2026, 3, 10)
    assert drift.parse_balance_date(evening) == date(2026, 3, 11)
    assert drift.balance_day("garbage") is None
