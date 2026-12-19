"""The Tax tab's dividends and interest (#1346 PR A2, decision 369): a
calendar year's `income.dividends` and `income.interest` (and their
children) on the taxable accounts, by decision 343's leg rule, with the
rows that brought money in uncategorized counted, never added. Synthetic
data only."""

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from purser.core import performance as perf
from purser.investments import series, tax
from tests.conftest import today
from tests.test_performance_flows import _account, _flat


def _year() -> int:
    return today().year - 1


def test_dividends_and_interest_and_nothing_else(clean_db: None, db_session: Session) -> None:
    y = _year()
    broker = _account(db_session, "Broker")
    _flat(db_session, broker, "income.salary", "1000", date(y - 1, 6, 1))
    _flat(db_session, broker, "income.dividends", "40", date(y, 3, 1))
    _flat(db_session, broker, "income.dividends.qualified", "10", date(y, 4, 1))
    _flat(db_session, broker, "income.interest", "5", date(y, 5, 1))
    _flat(db_session, broker, "income.capital_gains", "25", date(y, 6, 1))
    _flat(db_session, broker, "income.tax_refund", "7", date(y, 7, 1))
    _flat(db_session, broker, "income.uncategorized", "200", date(y, 8, 1))
    _flat(db_session, broker, "expenses.uncategorized", "-50", date(y, 9, 1))
    _flat(db_session, broker, "income.dividends", "99", date(y - 1, 12, 31))  # last year
    found = tax.income(db_session, tax.scope(db_session, account_id=broker.id), y)
    assert (found.dividends, found.interest) == (Decimal(50), Decimal(5))
    assert found.uncategorized_rows == 1  # the money-in row only


def test_left_out_accounts_add_nothing(clean_db: None, db_session: Session) -> None:
    y = _year()
    broker = _account(db_session, "Broker")
    ira = _account(db_session, "Ira")
    from purser import ledger

    ledger.update_account(
        db_session, account_id=ira.id, investment_kind="traditional_ira", actor_token_id=None
    )
    _flat(db_session, broker, "income.dividends", "40", date(y, 3, 1))
    _flat(db_session, ira, "income.dividends", "60", date(y, 3, 1))
    found = tax.income(db_session, tax.scope(db_session), y)
    assert found.dividends == Decimal(40)


def test_it_equals_performance_income_for_an_account_tracked_all_year(
    clean_db: None, db_session: Session
) -> None:
    y = _year()
    broker = _account(db_session, "Broker")
    _flat(db_session, broker, "income.salary", "1000", date(y - 1, 6, 1))
    _flat(db_session, broker, "income.dividends", "40", date(y, 3, 1))
    _flat(db_session, broker, "income.interest", "6", date(y, 10, 1))
    db_session.commit()  # the running balances are written at commit
    scope = series.scope_series(db_session, [broker], date(y, 1, 1), date(y, 12, 31))
    found = tax.income(db_session, tax.scope(db_session, account_id=broker.id), y)
    assert found.dividends + found.interest == perf.figures(scope.series).income == Decimal(46)
