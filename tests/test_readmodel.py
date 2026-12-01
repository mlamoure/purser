"""readmodel views: public contract pins, correctness against seed-demo,
read-only role, and dashboard queries actually executing."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.conftest import PinnedClock, today

DASHBOARDS = sorted((Path(__file__).parent.parent / "grafana" / "dashboards").glob("*.json"))

# The public contract: these columns may grow but must never change or vanish
# within v1 (readmodel views are versioned).
CONTRACT = {
    # v2 replaces v1_transactions_flat (#137): payee + description were
    # encrypted, so they left the plaintext direct-SQL/Grafana contract.
    "v2_transactions_flat": [
        "id",
        "date",
        "status",
        "origin",
        "amount",
        "account_path",
        "category_path",
        "is_transfer",
        "created_at",
    ],
    "v1_spending_by_category_month": ["month", "category_path", "total", "transaction_count"],
    "v1_net_worth_daily": [
        "as_of",
        "currency",
        "assets",
        "liabilities",
        "net_worth",
        "computed_at",
    ],
    "v1_forecast_daily": ["day", "account_path", "projected_balance"],
    "v1_holdings_latest": [
        "account_path",
        "symbol",
        "as_of",
        "quantity",
        "cost_basis",
        "market_value",
    ],
    # Budgets (#706, decision 145): the amount in effect per budget,
    # category and month, to set beside v1_spending_by_category_month.
    "v1_budget_month": [
        "budget_id",
        "budget_name",
        "is_active",
        "month",
        "category_path",
        "kind",
        "period",
        "amount",
    ],
}


@pytest.fixture
def demo(clean_db: None, migrated_engine: Engine) -> None:
    from purser.db import get_sessionmaker
    from purser.networth import materialize_day
    from purser.seed import seed_demo

    session: Session
    with get_sessionmaker()() as session:
        seed_demo(session)
        materialize_day(session, today())
        session.commit()


# seed-demo also fills the current month up to the ledger day (#733), so
# what the views hold depends on the day of the month. The views that read
# only the ledger are checked on the run's own day and on the 1st, the 15th
# and the last day of a month; the forecast view starts at the database's
# own ledger day, so its tests stay on the run's day (``demo``).
@pytest.fixture(
    params=[None, date(2026, 3, 1), date(2026, 3, 15), date(2026, 3, 31)],
    ids=["today", "first", "mid", "last"],
)
def demo_day(
    request: pytest.FixtureRequest,
    clean_db: None,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> date:
    """seed-demo run on the parametrized ledger day; returns that day."""
    from purser.db import get_sessionmaker
    from purser.seed import seed_demo

    if request.param is not None:
        day: date = request.param
        pinned_clock.set(datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC))
    session: Session
    with get_sessionmaker()() as session:
        seed_demo(session)
        session.commit()
    return today()


class TestContract:
    def test_view_columns_are_pinned(self, migrated_engine: Engine) -> None:
        with migrated_engine.connect() as conn:
            for view, expected_columns in CONTRACT.items():
                rows = conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'readmodel' AND table_name = :v "
                        "ORDER BY ordinal_position"
                    ),
                    {"v": view},
                ).scalars()
                assert list(rows) == expected_columns, f"contract broken for {view}"

    def test_read_role_has_select_on_every_view(self, migrated_engine: Engine) -> None:
        with migrated_engine.connect() as conn:
            for view in CONTRACT:
                ok = conn.execute(
                    text("SELECT has_table_privilege('purser_read', :v, 'SELECT')"),
                    {"v": f"readmodel.{view}"},
                ).scalar_one()
                assert ok, f"purser_read cannot read {view}"


class TestAgainstSeedDemo:
    def test_flat_view_matches_ledger_semantics(
        self, demo_day: date, migrated_engine: Engine
    ) -> None:
        from purser.seed import DEMO_TRANSFER_DAY

        with migrated_engine.connect() as conn:
            statuses = set(
                conn.execute(
                    text("SELECT DISTINCT status FROM readmodel.v2_transactions_flat")
                ).scalars()
            )
            assert statuses <= {"pending", "posted"}
            transfers = conn.execute(
                text("SELECT COUNT(*) FROM readmodel.v2_transactions_flat WHERE is_transfer")
            ).scalar_one()
            # One per complete month, and this month's once its day has come.
            assert transfers == 2 + (demo_day.day >= DEMO_TRANSFER_DAY)

    def test_spending_by_month_sums_are_right(
        self, demo_day: date, migrated_engine: Engine
    ) -> None:
        from purser.seed import DEMO_SPEND

        with migrated_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT month, SUM(total) FROM readmodel.v1_spending_by_category_month "
                    "GROUP BY month ORDER BY month"
                )
            ).all()
        # Each complete month's expense legs:
        # 84.12+23.40+118.55+56.80+102.33+6.25+1850+64.90
        totals = [Decimal(total) for _, total in rows]
        assert totals[:2] == [Decimal("2306.35"), Decimal("2306.35")]
        # The current month holds the same purchases up to the ledger day,
        # and no row at all before the first of them.
        to_date = sum(
            (-Decimal(amount) for day, _, _, amount, _ in DEMO_SPEND if day <= demo_day.day),
            Decimal("0"),
        )
        assert totals[2:] == ([to_date] if to_date else [])

    def test_net_worth_daily_materialized(self, demo: None, migrated_engine: Engine) -> None:
        with migrated_engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT assets, liabilities, net_worth FROM readmodel.v1_net_worth_daily "
                    "ORDER BY as_of DESC LIMIT 1"
                )
            ).one()
        assert Decimal(row.net_worth) == Decimal(row.assets) - Decimal(row.liabilities)

    def test_forecast_daily_reflects_rent_instances(
        self, demo: None, migrated_engine: Engine
    ) -> None:
        with migrated_engine.connect() as conn:
            first, last = conn.execute(
                text(
                    "SELECT MIN(projected_balance), MAX(projected_balance) "
                    "FROM (SELECT projected_balance FROM readmodel.v1_forecast_daily "
                    "WHERE account_path = 'assets.checking' ORDER BY day) sub"
                )
            ).one()
        # Rent instances (-1850) land inside the horizon: projection must dip.
        assert Decimal(first) < Decimal(last)

    def test_dashboard_queries_execute_against_the_schema(
        self, demo: None, migrated_engine: Engine
    ) -> None:
        """The 'dashboards import and render' proxy: every panel query runs."""
        assert len(DASHBOARDS) == 3
        with migrated_engine.connect() as conn:
            for path in DASHBOARDS:
                spec = json.loads(path.read_text())
                assert spec["__inputs"][0]["pluginId"] == "postgres"
                assert spec["panels"], f"{path.name} has no panels"
                for panel in spec["panels"]:
                    for target in panel.get("targets", []):
                        sql = target["rawSql"].replace("$__timeFilter(as_of)", "as_of IS NOT NULL")
                        conn.execute(text(sql)).fetchall()  # must not raise
