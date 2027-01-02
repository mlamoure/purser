"""`purser seed-demo` — a small realistic dataset (a few accounts, two
complete months of transactions and the current month to date, one transfer
pair a month, one recurring bill and an active budget) so matching,
forecasting, budgets and the Grafana views have something to show."""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import amount_choice, audit, budgets, clock, matching, schedules
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.models import Account, Budget, Transaction

# Days of the month; every one exists in every month (none is past the 28th).
DEMO_PAYDAYS = (1, 15)
DEMO_TRANSFER_DAY = 16
DEMO_SPEND = [
    # (day of the month, account, category, amount, payee)
    (3, "assets.checking", "expenses.groceries", "-84.12", "Safeway"),
    (5, "liabilities.card", "expenses.dining", "-23.40", "Chipotle"),
    (8, "assets.checking", "expenses.utilities", "-118.55", "City Utilities"),
    (11, "liabilities.card", "expenses.dining", "-56.80", "Olive Garden"),
    (12, "assets.checking", "expenses.groceries", "-102.33", "Safeway"),
    (17, "liabilities.card", "expenses.dining.coffee", "-6.25", "Blue Bottle"),
    (19, "assets.checking", "expenses.housing", "-1850.00", "Landlord LLC"),
    (24, "liabilities.card", "expenses.groceries", "-64.90", "Trader Joes"),
]
# DEMO_SPEND is the current month. Restaurants, coffee and the one-a-month
# grocery run are not bills (#787): in the two months before it they fall on
# other days, and the two restaurants split dining differently, so the daily
# schedule detection does not propose them as recurring charges. Each
# month's total per category stays the same. Every month-to-month gap they
# leave (18 to 23 days, or 37 to 51) fits no cadence the detector knows, in
# months of any length. Payroll, utilities and the rent keep their days.
# payee: ((day, amount) two months ago, (day, amount) last month)
DEMO_EARLIER_MONTHS = {
    "Chipotle": ((3, "-19.85"), (14, "-27.15")),
    "Olive Garden": ((9, "-60.35"), (21, "-53.05")),
    # The only coffee row, so its amount is the coffee total: only its day moves.
    "Blue Bottle": ((10, "-6.25"), (26, "-6.25")),
    "Trader Joes": ((22, "-64.90"), (13, "-64.90")),
}


# The card's name is neutral on purpose (#737): demo data names no real
# institution.
DEMO_CARD = "Example Card"

DEMO_BUDGET = "Demo budget"
# (category, period, amount) against DEMO_SPEND's months, each of which
# spends 251.35 on groceries, 86.45 on dining (6.25 of it coffee), 118.55 on
# utilities and 1850.00 on housing, and earns 4800.00. In a complete month
# housing (1850.00 of 1800.00) and dining (86.45 of 75.00) are over while
# groceries, coffee and salary are on track. The current month holds the
# same rows up to the ledger day (#733): before the 19th housing is
# projected over (the rent schedule's 1850.00 is still to come), from the
# 19th it is over, and dining is over from the 11th. Utilities is the yearly
# line, coffee a sub-allocation of dining.
DEMO_BUDGET_LINES = [
    ("income.salary", "monthly", "4800.00"),
    ("expenses.housing", "monthly", "1800.00"),
    ("expenses.groceries", "monthly", "300.00"),
    ("expenses.dining", "monthly", "75.00"),
    ("expenses.dining.coffee", "monthly", "10.00"),
    ("expenses.utilities", "yearly", "1200.00"),
]


def _seed_budget(session: Session, starts_on: date) -> int:
    """The demo budget, through the budget service like any other caller.
    Idempotent: an unarchived budget of that name is left alone. It is made
    active only when no budget is, so a forced seed never takes over a
    budget someone already tracks. Every line names its effective_from (the
    budget's start; January 1 for the yearly line), so the seed does not
    depend on the service's defaults for lines given at creation."""
    taken = session.execute(
        select(Budget.id).where(
            func.lower(Budget.name) == DEMO_BUDGET.lower(), Budget.archived_at.is_(None)
        )
    ).first()
    if taken is not None:
        return 0
    active = session.execute(select(Budget.id).where(Budget.is_active)).first()
    budgets.create_budget(
        session,
        name=DEMO_BUDGET,
        notes="Synthetic demo budget sized against the seeded transactions.",
        starts_on=starts_on,
        lines=[
            budgets.LineChange(
                category=category,
                period=period,
                amount=Decimal(amount),
                effective_from=starts_on if period == "monthly" else starts_on.replace(month=1),
            )
            for category, period, amount in DEMO_BUDGET_LINES
        ],
        activate=active is None,
        token=None,
    )
    return 1


def _has_user_data(session: Session) -> bool:
    """Anything beyond what the migrations seed — the category tree and the
    system account equity.securities (0043, decision 103) — counts as user
    data: a real account, or any transaction. (Checking a specific demo path
    is not enough — a live install whose accounts happen to use other paths
    must never be seeded over, #217. Connections are deliberately not
    consulted: an unmapped connection carries no ledger state.)"""
    seeded_types = ledger_service.CATEGORY_TYPES | ledger_service.SYSTEM_TYPES
    real_account = session.execute(
        select(Account.id).where(Account.type.not_in(seeded_types)).limit(1)
    ).scalar_one_or_none()
    if real_account is not None:
        return True
    return session.execute(select(Transaction.id).limit(1)).scalar_one_or_none() is not None


def seed_demo(session: Session, *, force: bool = False) -> dict[str, int]:
    if _has_user_data(session):
        if not force:
            return {"skipped": 1}
        # Guardrail 5: a forced seed over user data leaves an explicit trail.
        audit.record(
            session,
            actor_token_id=None,
            action="seed.force",
            entity_type="system",
            after={"reason": "seed-demo --force over existing user data"},
        )

    def acct(name: str, type_: str, path: str) -> Account:
        # Get-or-create: migration 0012 ships the default category tree, so
        # demo paths like 'expenses' and 'income.salary' usually exist already.
        existing = session.execute(select(Account).where(Account.path == path)).scalar_one_or_none()
        if existing is not None:
            return existing
        return ledger_service.create_account(
            session, name=name, type_=type_, path=path, actor_token_id=None
        )

    acct("Checking", "checking", "assets.checking")
    acct("Savings", "savings", "assets.savings")
    acct(DEMO_CARD, "credit_card", "liabilities.card")
    for name, path in [
        ("Expenses", "expenses"),
        ("Groceries", "expenses.groceries"),
        ("Dining", "expenses.dining"),
        ("Coffee", "expenses.dining.coffee"),
        ("Utilities", "expenses.utilities"),
        ("Housing", "expenses.housing"),
    ]:
        acct(name, "category_expense", path)
    acct("Income", "category_income", "income")
    acct("Salary", "category_income", "income.salary")

    today = clock.ledger_today()
    this_month = today.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    first_month = (last_month - timedelta(days=1)).replace(day=1)
    created = 0
    # Two complete months, then the current month to date (#733): the same
    # rows (restaurants, coffee and the grocery run on other days in the
    # earlier months, #787), limited in the current month to those dated on
    # or before the ledger day, so the budget, the Dashboard and the reports
    # open on a month with activity.
    # What the current month still owes comes from the schedules below (the
    # rent, until its 19th).
    for months_ago, month_start in ((2, first_month), (1, last_month), (0, this_month)):
        # Paychecks on the 1st and 15th.
        for payday in DEMO_PAYDAYS:
            when = month_start.replace(day=payday)
            if when > today:
                continue
            ledger_service.create_flat_transaction(
                session,
                account_ref="assets.checking",
                category_ref="income.salary",
                amount=Decimal("2400.00"),
                date=when,
                payee_name="Acme Corp Payroll",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
            )
            created += 1
        for day, account, category, amount, payee in DEMO_SPEND:
            if months_ago and payee in DEMO_EARLIER_MONTHS:
                day, amount = DEMO_EARLIER_MONTHS[payee][2 - months_ago]
            when = month_start.replace(day=day)
            if when > today:
                continue
            ledger_service.create_flat_transaction(
                session,
                account_ref=account,
                category_ref=category,
                amount=Decimal(amount),
                date=when,
                payee_name=payee,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
            )
            created += 1
        # One transfer pair per month: checking -> savings.
        when = month_start.replace(day=DEMO_TRANSFER_DAY)
        if when > today:
            continue
        ledger_service.create_transfer(
            session,
            from_account_ref="assets.checking",
            to_account_ref="assets.savings",
            amount=Decimal("400.00"),
            date=when,
            description="Monthly savings transfer",
            requested_status=core.Status.POSTED,
            token=None,
        )
        created += 1

    # One recurring bill: rent on the 19th, materialized as expected instances.
    schedules.create_schedule(
        session,
        name="Rent",
        account_ref="assets.checking",
        rrule="FREQ=MONTHLY;BYMONTHDAY=19",
        amount_type="fixed",
        amount=Decimal("-1850.00"),
        payee_name="Landlord LLC",
        category_path="expenses.housing",
        token=None,
    )
    # One recurring transfer (#232): the card is paid in full from checking on
    # the 5th — instances are two-leg expected transfers. The card has no
    # closing day, so the next one is what it owes; the rest are a month of
    # DEMO_SPEND on the card until there are past payments to average.
    schedules.create_schedule(
        session,
        name=f"{DEMO_CARD} payment",
        account_ref="assets.checking",
        counterparty_account_ref="liabilities.card",
        rrule="FREQ=MONTHLY;BYMONTHDAY=5",
        choice=amount_choice.Request(
            amount_from=amount_choice.CURRENT_BALANCE, amount=Decimal("151.35"), amount_set=True
        ),
        token=None,
    )
    matching.run_matching(session)
    # The budget starts with the seeded history (the first of two months
    # ago), so every seeded month is judged against it.
    seeded_budgets = _seed_budget(session, first_month)
    return {
        "accounts": 12,
        "transactions": created,
        "schedules": 2,
        "budgets": seeded_budgets,
    }


def seed_demo_command(*, force: bool = False) -> None:
    from purser.cli import run_migrations
    from purser.db import get_sessionmaker

    run_migrations()
    with get_sessionmaker()() as session:
        stats = seed_demo(session, force=force)
        session.commit()
    print(f"seed-demo: {stats}")
