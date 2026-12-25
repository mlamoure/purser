"""Tracking budgets: the service behind the REST routes and the MCP budget
tools (issue #706, DESIGN §3.8, decision 143).

A budget is a set of targets on existing categories, measured against the
ledger; it never assigns money, holds a balance or writes to the ledger. The
maths lives in ``purser.core.budgets``; this module loads versions and
category totals, writes the two tables with an audit row per mutation, and
returns plain payloads (dicts with ``Decimal`` money, rounded to cents) that
REST serializes and the MCP tools fit to a response budget without
re-querying: ``budget_status`` returns every row plus exact totals.

Actuals come from ``ledger.reporting.category_legs``, the same conditions as
``spending_summary``; ``scheduled_remaining`` comes from the forecast's own
occurrence enumeration (``schedules.forecast_items``), so budget, spending
report and forecast cannot disagree.
"""

import enum
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purser import audit, clock, events
from purser import ledger as ledger_service
from purser.core import budgets as core
from purser.ledger import LedgerError, NotFoundError, check_path
from purser.ledger.reporting import balance_adjustments, category_legs, category_totals
from purser.models import Account, ApiToken, Budget, BudgetLine, Event, Schedule
from purser.privacy import Emits

# pg_advisory_xact_lock(BUDGET_LOCK, 0): one budget-header write at a time,
# so two concurrent activations serialize (the later wins, the earlier stays
# as a scenario) and a name check cannot race its insert. The partial unique
# index budgets_one_active is the backstop.
BUDGET_LOCK = 1347773014

ACTIVE_REF = "active"
NAME_MAX = 200
LINES_MAX = 1000
LOOKBACK_MIN = 3
LOOKBACK_MAX = 36
HISTORY_MAX_MONTHS = 60
RANGE_MAX_DAYS = 3660  # ten years: a range report reads one query per window
UNBUDGETED_TOP = 5
_MONEY_INTEGER_DIGITS = 16  # NUMERIC(20,4)
_MONEY_PLACES = 4


# Minimal disclosure (#437, #613): what the budget reads emit that a caller
# can withhold, shared by the MCP tools and resources and the REST reads. A
# budget's name and notes are the user's text (description). A line's own
# figures (its target and everything derived from it, and what its schedules
# still expect) are single amounts; actuals, history facts and totals are
# aggregates and stay.
LINE_AMOUNTS = (
    "budget",
    "variance",
    "expected_to_date",
    "vs_expected",
    "scheduled_remaining",
    "left",
    "per_day",
    "ytd.budget",
    "ytd.variance",
    "everything_else.budget",
    "everything_else.variance",
)
STATUS_EMITS = Emits(
    description=("budget.name",),
    amount=(
        *(f"{group}[].{key}" for group in ("lines", "yearly_lines") for key in LINE_AMOUNTS),
        "covering_line.budget",
        "covering_line.left",
        "warnings[].budget",
        "warnings[].allocated",
    ),
)
HISTORY_EMITS = Emits(description=("budget.name",), amount=("lines[].series[].budget",))
SUGGESTIONS_EMITS = Emits(amount=("rows[].scheduled_monthly", "rows[].suggested.amount"))


class BudgetConflict(LedgerError):
    """A name already taken among unarchived budgets -> 409 at the API."""


NAMES_LISTED = 5  # budget names an unknown-name refusal lists


class UnknownBudgetName(NotFoundError):
    """No budget has this name. The message lists a few existing names (the
    MCP layer drops them when the call withholds descriptions)."""

    def __init__(self, ref: str, names: Sequence[str]) -> None:
        self.ref = ref
        self.names = list(names)
        super().__init__(self.render(with_names=True))

    def render(self, *, with_names: bool) -> str:
        base = f"no budget is named {self.ref!r}"
        if not self.names:
            return f"{base}: no budget exists yet"
        if not with_names:
            return f"{base}: list_budgets lists them"
        shown = ", ".join(repr(n) for n in self.names[:NAMES_LISTED])
        more = len(self.names) - NAMES_LISTED
        return f"{base}; the budgets are {shown}" + (f" and {more} more" if more > 0 else "")


class _Keep(enum.Enum):
    KEEP = "keep"


# ``LineChange.month_amounts`` when the caller did not pass any: an edit keeps
# the seasonal amounts of the version it supersedes (None clears them).
KEEP = _Keep.KEEP


@dataclass(frozen=True)
class LineChange:
    """One entry of a line batch (``PUT /budgets/{id}/lines``, ``save_budget``).

    ``category`` is a category path or id. ``period`` defaults to the line's
    current period (monthly for a new line). ``effective_from`` defaults to
    the current ledger month (monthly) or January 1 of the current year
    (yearly), never before the budget starts; for a line given when the
    budget is created, to the budget's start (January 1 of its year for a
    yearly line); for a line whose versions all lie ahead, to its first
    version's date. ``remove`` ends the line from ``effective_from``; without
    it ``amount`` is required. ``month_amounts`` (monthly only) is twelve
    per-calendar-month amounts, January first, None falling back to
    ``amount``; ``KEEP`` (the default) keeps the seasonal amounts of the
    version in effect on ``effective_from``, None clears them."""

    category: str
    period: str | None = None
    amount: Decimal | None = None
    month_amounts: Sequence[Decimal | None] | _Keep | None = KEEP
    effective_from: date | None = None
    remove: bool = False


@dataclass
class _Line:
    account: Account
    rows: list[BudgetLine] = field(default_factory=list)

    @property
    def path(self) -> str:
        return str(self.account.path)

    @property
    def kind(self) -> str:
        return core.INCOME if self.account.type == "category_income" else core.EXPENSE

    @property
    def versions(self) -> list[core.Version]:
        return core.ordered(_version(row) for row in self.rows)

    def reading(self, raw: Decimal) -> Decimal:
        """A category-leg sum as this line reads it: spending positive for an
        expense line, money received positive for an income line."""
        return -raw if self.kind == core.INCOME else raw


def _version(row: BudgetLine) -> core.Version:
    return core.Version(
        effective_from=row.effective_from,
        period=row.period,
        amount=Decimal(row.amount) if row.amount is not None else None,
        month_amounts=(
            tuple(Decimal(v) if v is not None else None for v in row.month_amounts)
            if row.month_amounts is not None
            else None
        ),
    )


def _version_out(version: core.Version) -> dict[str, Any]:
    """A version as reads return it, amounts to cents like the reports."""
    return {
        "effective_from": version.effective_from,
        "period": version.period,
        "amount": _opt(version.amount),
        "month_amounts": (
            [_opt(v) for v in version.month_amounts] if version.month_amounts else None
        ),
    }


def _c(value: Decimal) -> Decimal:
    return core.cents(value)


# The start of a sum of rounded figures, so an empty one reads 0.00.
_NIL = Decimal("0.00")


def _opt(value: Decimal | None) -> Decimal | None:
    return _c(value) if value is not None else None


def _lock(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": BUDGET_LOCK})


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _load_lines(session: Session, budget_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, list[_Line]]:
    """Every line of each budget, versions ordered, accounts loaded once."""
    ids = list(budget_ids)
    out: dict[uuid.UUID, list[_Line]] = {bid: [] for bid in ids}
    if not ids:
        return out
    rows = list(
        session.execute(
            select(BudgetLine)
            .where(BudgetLine.budget_id.in_(ids))
            .order_by(BudgetLine.effective_from)
        ).scalars()
    )
    account_ids = {row.account_id for row in rows}
    accounts = (
        {
            a.id: a
            for a in session.execute(select(Account).where(Account.id.in_(account_ids))).scalars()
        }
        if account_ids
        else {}
    )
    grouped: dict[tuple[uuid.UUID, uuid.UUID], _Line] = {}
    for row in rows:
        key = (row.budget_id, row.account_id)
        if key not in grouped:
            grouped[key] = _Line(account=accounts[row.account_id])
        grouped[key].rows.append(row)
    for (budget_id, _), line in sorted(grouped.items(), key=lambda kv: kv[1].path):
        out[budget_id].append(line)
    return out


def resolve_budget(session: Session, ref: str | uuid.UUID) -> Budget:
    """A budget by id, by ``active`` (the active budget) or by exact name
    (case-insensitive; an unarchived budget wins over an archived one)."""
    if isinstance(ref, uuid.UUID):
        found = session.get(Budget, ref)
        if found is None:
            raise NotFoundError(f"budget {ref} not found")
        return found
    value = ref.strip()
    if value.lower() == ACTIVE_REF:
        active = session.execute(select(Budget).where(Budget.is_active)).scalar_one_or_none()
        if active is None:
            raise NotFoundError("no budget is active")
        return active
    try:
        return resolve_budget(session, uuid.UUID(value))
    except ValueError:
        pass
    named = session.execute(
        select(Budget)
        .where(func.lower(Budget.name) == value.lower())
        .order_by(Budget.archived_at.is_not(None), Budget.created_at.desc())
    ).scalars()
    first = next(iter(named), None)
    if first is None:
        names = session.execute(
            select(Budget.name)
            .where(Budget.archived_at.is_(None))
            .order_by(Budget.is_active.desc(), func.lower(Budget.name))
        ).scalars()
        raise UnknownBudgetName(value, list(names))
    return first


def _today() -> date:
    return clock.ledger_today()


def _current_version(line: _Line, budget: Budget, today: date) -> core.Version | None:
    return core.current_version(line.versions, today, budget.starts_on)


def _current_lines(lines: Sequence[_Line], budget: Budget, today: date) -> list[_Line]:
    """Lines with an amount in effect now (or, for a budget that starts later,
    at its start). A line whose versions all lie ahead is upcoming, not
    current."""
    return [line for line in lines if core.is_current(line.versions, today, budget.starts_on)]


def _probe(budget: Budget, today: date) -> date:
    """The day "now" means for a budget: today, or its start if later."""
    return max(today, budget.starts_on)


def _current_placements(
    lines: Sequence[_Line], budget: Budget, today: date
) -> tuple[list[_Line], dict[str, core.Placement]]:
    """The current lines and their hierarchy now (the carve-out rule over
    each line's current period)."""
    current = _current_lines(lines, budget, today)
    periods = {}
    for line in current:
        version = _current_version(line, budget, today)
        assert version is not None  # current lines have one
        periods[line.path] = version.period
    return current, core.place(periods)


def _monthly_equivalent(lines: Sequence[_Line], budget: Budget, today: date) -> dict[str, Decimal]:
    """The current lines that count as top-most (a carved-out line beside its
    ancestor) as monthly figures, each rounded before summing."""
    current, placements = _current_placements(lines, budget, today)
    totals = {core.INCOME: _NIL, core.EXPENSE: _NIL}
    for line in current:
        if placements[line.path].top_most:
            totals[line.kind] += _c(core.monthly_equivalent(line.versions, today, budget.starts_on))
    return {
        "income": totals[core.INCOME],
        "expense": totals[core.EXPENSE],
        "net": totals[core.INCOME] - totals[core.EXPENSE],
    }


def _summary(budget: Budget, lines: Sequence[_Line], today: date) -> dict[str, Any]:
    return {
        "id": budget.id,
        "name": budget.name,
        "notes": budget.notes,
        "starts_on": budget.starts_on,
        "is_active": budget.is_active,
        "archived_at": budget.archived_at,
        "copied_from_id": budget.copied_from_id,
        "line_count": len(_current_lines(lines, budget, today)),
        "monthly_equivalent": _monthly_equivalent(lines, budget, today),
        "created_at": budget.created_at,
        "updated_at": budget.updated_at,
    }


def _header(budget: Budget) -> dict[str, Any]:
    return {
        "id": budget.id,
        "name": budget.name,
        "is_active": budget.is_active,
        "starts_on": budget.starts_on,
    }


# ---------------------------------------------------------------------------
# Reads: list and get
# ---------------------------------------------------------------------------


def list_budgets(session: Session, *, include_archived: bool = False) -> list[dict[str, Any]]:
    """Every unarchived budget (and archived ones on request), the active
    one first: its summary with the monthly-equivalent income, expense and
    net of its current top-most lines, so scenarios compare at headline
    level without arithmetic."""
    stmt = select(Budget).order_by(Budget.is_active.desc(), func.lower(Budget.name), Budget.id)
    if not include_archived:
        stmt = stmt.where(Budget.archived_at.is_(None))
    budgets = list(session.execute(stmt).scalars())
    lines = _load_lines(session, [b.id for b in budgets])
    today = _today()
    return [_summary(b, lines[b.id], today) for b in budgets]


def get_budget(session: Session, budget: Budget, *, history: bool = False) -> dict[str, Any]:
    """A budget's summary and its current lines (each line's version in
    effect now, and its next dated change); ``upcoming_lines`` are the lines
    whose versions all lie ahead (their first version, dated when it starts,
    and the change after it). ``history`` adds every version and the lines
    that have ended. ``warnings`` lists over-allocations now. Amounts are to
    cents."""
    lines = _load_lines(session, [budget.id])[budget.id]
    today = _today()
    out = _summary(budget, lines, today)
    rows: list[dict[str, Any]] = []
    upcoming_rows: list[dict[str, Any]] = []
    for line in lines:
        versions = line.versions
        current = _current_version(line, budget, today)
        if current is None:
            if versions:
                upcoming_rows.append(_line_out(line, versions[0], versions, history=history))
            continue
        later = [v for v in versions if v.effective_from > current.effective_from]
        if current.amount is None and not later and not history:
            continue
        rows.append(_line_out(line, current, versions, history=history))
    out["lines"] = rows
    out["upcoming_lines"] = upcoming_rows
    out["warnings"] = _allocation_warnings(lines, budget, today)
    return out


def _line_out(
    line: _Line, shown: core.Version, versions: Sequence[core.Version], *, history: bool
) -> dict[str, Any]:
    later = [v for v in versions if v.effective_from > shown.effective_from]
    return {
        "category": line.path,
        "category_id": line.account.id,
        "kind": line.kind,
        **_version_out(shown),
        "ended": shown.amount is None,
        "next_change": _version_out(later[0]) if later else None,
        "versions": [_version_out(v) for v in versions] if history else None,
    }


def _allocation_warnings(
    lines: Sequence[_Line], budget: Budget, today: date
) -> list[dict[str, Any]]:
    """Over-allocations now, between lines of the same period only (a
    carved-out line never counts against its ancestor): monthly lines on
    the current month's amounts, yearly lines on the current year's."""
    probe = _probe(budget, today)
    current, placements = _current_placements(lines, budget, today)
    budgets: dict[str, Decimal] = {}
    for line in current:
        version = _current_version(line, budget, today)
        assert version is not None and version.amount is not None
        if version.period == core.MONTHLY:
            budgets[line.path] = version.month_amount(probe.month) or core.ZERO
        else:
            budgets[line.path] = version.amount
    return _same_period_warnings(placements, budgets)


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned:
        raise LedgerError("a budget needs a name")
    if len(cleaned) > NAME_MAX:
        raise LedgerError(f"a budget name is at most {NAME_MAX} characters")
    return cleaned


def _clean_notes(notes: str | None) -> str | None:
    if notes is None:
        return None
    cleaned = notes.strip()
    return cleaned or None


def _check_name_free(session: Session, name: str, *, exclude: uuid.UUID | None = None) -> None:
    stmt = select(Budget.id).where(
        func.lower(Budget.name) == name.lower(), Budget.archived_at.is_(None)
    )
    if exclude is not None:
        stmt = stmt.where(Budget.id != exclude)
    if session.execute(stmt.limit(1)).scalar_one_or_none() is not None:
        raise BudgetConflict(f"a budget named {name!r} already exists")


def _audit_shape(budget: Budget) -> dict[str, Any]:
    return {
        "name": budget.name,
        "notes": budget.notes,
        "starts_on": budget.starts_on.isoformat(),
        "is_active": budget.is_active,
        "archived": budget.archived_at is not None,
    }


def _record(
    session: Session,
    *,
    action: str,
    budget: Budget,
    token: ApiToken | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="budget",
        entity_id=budget.id,
        before=before,
        after=after,
    )


def _touch(budget: Budget, token: ApiToken | None) -> None:
    budget.updated_at = _now()
    budget.updated_by = token.id if token else None


def _flush(session: Session) -> None:
    """Flush, turning a unique-index race the lock should have prevented
    into a 409 rather than a 500."""
    try:
        session.flush()
    except IntegrityError as exc:
        raise BudgetConflict(
            "another change to budgets landed at the same time; try again"
        ) from exc


def _activate(session: Session, budget: Budget, token: ApiToken | None) -> None:
    """Make ``budget`` the active one; the previous active budget stays as a
    scenario. The caller holds the budget lock."""
    if budget.archived_at is not None:
        raise LedgerError(f"budget {budget.name!r} is archived: unarchive it before activating it")
    if budget.is_active:
        return
    previous = session.execute(
        select(Budget).where(Budget.is_active, Budget.id != budget.id).with_for_update()
    ).scalar_one_or_none()
    if previous is not None:
        previous.is_active = False
        _touch(previous, token)
        _flush(session)
        _record(
            session,
            action="budget.deactivate",
            budget=previous,
            token=token,
            after={"is_active": False, "replaced_by": str(budget.id)},
        )
    budget.is_active = True
    _touch(budget, token)
    _flush(session)
    _record(
        session,
        action="budget.activate",
        budget=budget,
        token=token,
        after={
            "is_active": True,
            "replaced": str(previous.id) if previous is not None else None,
        },
    )


def _deactivate(session: Session, budget: Budget, token: ApiToken | None) -> None:
    if not budget.is_active:
        return
    budget.is_active = False
    _touch(budget, token)
    _flush(session)
    _record(
        session, action="budget.deactivate", budget=budget, token=token, after={"is_active": False}
    )


def _check_money(value: Decimal, what: str) -> None:
    if not value.is_finite():
        raise LedgerError(f"{what} must be a finite decimal amount")
    if value < 0:
        raise LedgerError(f"{what} is never negative (an income line reads money received)")
    exponent = value.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    if places > _MONEY_PLACES:
        raise LedgerError(f"{what} allows at most {_MONEY_PLACES} decimal places")
    if len(value.as_tuple().digits) - places > _MONEY_INTEGER_DIGITS:
        raise LedgerError(f"{what} is too large")


def _resolve_category(session: Session, ref: str) -> Account:
    try:
        account = ledger_service.resolve_account(session, ref)
    except NotFoundError as exc:
        raise LedgerError(
            f"{ref!r} is not a category: list_categories (GET /categories) lists the ones "
            "that exist, and a budget creates none"
        ) from exc
    if ledger_service.is_system_account(account):
        ledger_service.refuse_system_account(account)
    if not ledger_service.is_category(account):
        raise LedgerError(
            f"{account.path} is not a category: a budget line targets an existing category"
        )
    balance = ledger_service.BALANCE_ADJUSTMENTS_PATH
    if account.path == balance or account.path.startswith(balance + "."):
        # Decision 182: corrections of a balance are never spending, so no
        # budget counts them and none can be set for them.
        raise LedgerError(
            f"{account.path} holds balance adjustments, which are never spending: a budget "
            "line cannot target it"
        )
    return account


def _default_effective_from(
    period: str,
    budget: Budget,
    today: date,
    versions: Sequence[core.Version],
    *,
    creating: bool,
) -> date:
    """Where an undated write takes effect. A line given when the budget is
    created: the budget's start (January 1 of its year for a yearly line),
    so a back-dated budget has its first months. A later edit: the current
    ledger month (January 1 of the current year for a yearly line), never
    before the budget starts. A line whose versions all lie ahead (upcoming)
    is edited where it starts, never pulled into this month."""
    if creating:
        return date(budget.starts_on.year, 1, 1) if period == core.YEARLY else budget.starts_on
    if period == core.YEARLY:
        default = date(max(today.year, budget.starts_on.year), 1, 1)
    else:
        default = max(core.month_start(today), budget.starts_on)
    if versions and core.version_on(versions, default) is None:
        return versions[0].effective_from
    return default


def _apply_line(
    session: Session,
    budget: Budget,
    change: LineChange,
    lines: dict[uuid.UUID, _Line],
    token: ApiToken | None,
    today: date,
    seen: set[tuple[uuid.UUID, date]],
    *,
    creating: bool = False,
) -> dict[str, Any]:
    """Validate and write one batch entry; returns its audit detail."""
    account = _resolve_category(session, change.category)
    line = lines.get(account.id)
    versions = line.versions if line is not None else []
    if change.period is not None and change.period not in core.PERIODS:
        raise LedgerError(f"period must be monthly or yearly, not {change.period!r}")
    probe = change.effective_from or max(core.month_start(today), budget.starts_on)
    in_effect = core.version_on(versions, probe) or (versions[0] if versions else None)
    period = change.period or (in_effect.period if in_effect is not None else core.MONTHLY)
    effective_from = change.effective_from or _default_effective_from(
        period, budget, today, versions, creating=creating
    )
    if effective_from.day != 1:
        raise LedgerError(
            f"effective_from {effective_from.isoformat()} is not the first of a month"
        )
    if period == core.YEARLY and effective_from.month != 1:
        raise LedgerError(f"a yearly line is dated January 1 ({effective_from.isoformat()} is not)")
    if period == core.MONTHLY and effective_from < budget.starts_on:
        raise LedgerError(
            f"effective_from {effective_from.isoformat()} is before the budget starts "
            f"({budget.starts_on.isoformat()})"
        )
    if period == core.YEARLY and effective_from.year < budget.starts_on.year:
        raise LedgerError(
            f"effective_from {effective_from.isoformat()} is before the budget's first year "
            f"({budget.starts_on.year})"
        )
    key = (account.id, effective_from)
    if key in seen:
        raise LedgerError(f"{account.path} is listed twice for {effective_from.isoformat()}")
    seen.add(key)
    rows = line.rows if line is not None else []
    by_date = {row.effective_from: row for row in rows}
    detail: dict[str, Any] = {
        "category": str(account.path),
        "effective_from": effective_from.isoformat(),
        "period": period,
    }
    previous = by_date.get(effective_from)
    if previous is not None:
        detail["before"] = {
            "period": previous.period,
            "amount": str(previous.amount) if previous.amount is not None else None,
            "month_amounts": (
                [str(amount) if amount is not None else None for amount in previous.month_amounts]
                if previous.month_amounts is not None
                else None
            ),
        }

    if change.remove:
        ended = _end_line(session, budget, account, rows, effective_from, change, token)
        detail["removed"] = True
        detail["action"] = "ended" if ended else "removed"
        return detail

    if change.amount is None:
        raise LedgerError("amount is required (remove: true ends a line)")
    _check_money(change.amount, "amount")
    month_amounts: tuple[Decimal | None, ...] | None = None
    if change.month_amounts is KEEP:
        # An amount-only edit keeps the seasonal amounts of the version it
        # supersedes (an explicit null clears them).
        basis = core.version_on(versions, effective_from)
        if (
            period == core.MONTHLY
            and basis is not None
            and basis.period == core.MONTHLY
            and basis.amount is not None
        ):
            month_amounts = basis.month_amounts
    elif change.month_amounts is not None:
        if period != core.MONTHLY:
            raise LedgerError("month_amounts applies to monthly lines only")
        if len(change.month_amounts) != 12:
            raise LedgerError("month_amounts holds exactly 12 amounts, January first")
        for index, value in enumerate(change.month_amounts):
            if value is not None:
                _check_money(value, f"month_amounts[{index}]")
        month_amounts = tuple(change.month_amounts)
    in_effect_then = core.version_on(versions, effective_from)
    candidate = core.Version(effective_from, period, change.amount, month_amounts)
    refusal = core.period_change_refusal(versions, candidate)
    if refusal is not None:
        raise LedgerError(refusal)
    stored = list(month_amounts) if month_amounts is not None else None
    if previous is not None:
        previous.period = period
        previous.amount = change.amount
        previous.month_amounts = stored
        previous.updated_at = _now()
        previous.updated_by = token.id if token else None
    else:
        row = BudgetLine(
            budget_id=budget.id,
            account_id=account.id,
            effective_from=effective_from,
            period=period,
            amount=change.amount,
            month_amounts=stored,
            created_by=token.id if token else None,
            updated_by=token.id if token else None,
        )
        session.add(row)
        if line is None:
            line = _Line(account=account)
            lines[account.id] = line
        line.rows.append(row)
    session.flush()
    detail["amount"] = str(change.amount)
    if month_amounts is not None:
        detail["month_amounts"] = [str(v) if v is not None else None for v in month_amounts]
    # What the write did, for the caller's confirmation: "added" when the
    # line had no target in effect on that date (new, ended or not started
    # yet), otherwise "changed".
    detail["action"] = (
        "changed" if in_effect_then is not None and in_effect_then.amount is not None else "added"
    )
    return detail


def _end_line(
    session: Session,
    budget: Budget,
    account: Account,
    rows: list[BudgetLine],
    effective_from: date,
    change: LineChange,
    token: ApiToken | None,
) -> bool:
    """``remove``: end the line from ``effective_from``. Versions dated after
    it go. When an earlier version with an amount exists, the line gets an
    ending version on that date: the version already dated there (an edit
    made earlier in the same period) becomes the ending one in place, never
    a delete and an insert on the same key. Without one (a removal on or
    before the first version) the line is deleted outright. A yearly line
    ends on a January 1 only. True when the line ended (its history stays),
    False when it was deleted outright."""
    if change.amount is not None or change.month_amounts not in (None, KEEP):
        raise LedgerError("remove takes no amount or month_amounts")
    if not rows:
        raise LedgerError(f"{account.path} has no line in this budget to remove")
    earlier = core.version_on(
        core.ordered(_version(r) for r in rows if r.effective_from < effective_from),
        effective_from,
    )
    ends = earlier is not None and earlier.amount is not None
    if ends and earlier is not None and earlier.period == core.YEARLY and effective_from.month != 1:
        raise LedgerError(
            f"{account.path} is a yearly line: it ends on a January 1 "
            f"({effective_from.isoformat()} is not)"
        )
    on_date = next((r for r in rows if r.effective_from == effective_from), None)
    for row in [r for r in rows if r.effective_from > effective_from]:
        session.delete(row)
        rows.remove(row)
    if ends and earlier is not None:
        if on_date is not None:
            on_date.period = earlier.period
            on_date.amount = None
            on_date.month_amounts = None
            on_date.updated_at = _now()
            on_date.updated_by = token.id if token else None
        else:
            ending = BudgetLine(
                budget_id=budget.id,
                account_id=account.id,
                effective_from=effective_from,
                period=earlier.period,
                amount=None,
                month_amounts=None,
                created_by=token.id if token else None,
                updated_by=token.id if token else None,
            )
            session.add(ending)
            rows.append(ending)
    elif on_date is not None:
        session.delete(on_date)
        rows.remove(on_date)
    session.flush()
    return ends


def _apply_lines(
    session: Session,
    budget: Budget,
    changes: Sequence[LineChange],
    token: ApiToken | None,
    *,
    creating: bool = False,
) -> list[dict[str, Any]]:
    """Apply a batch atomically: the first invalid entry refuses the whole
    batch (rolled back to a savepoint), naming the entry."""
    if len(changes) > LINES_MAX:
        raise LedgerError(f"a batch holds at most {LINES_MAX} lines")
    today = _today()
    lines = {line.account.id: line for line in _load_lines(session, [budget.id])[budget.id]}
    seen: set[tuple[uuid.UUID, date]] = set()
    details = []
    savepoint = session.begin_nested()
    try:
        for index, change in enumerate(changes):
            try:
                details.append(
                    _apply_line(
                        session, budget, change, lines, token, today, seen, creating=creating
                    )
                )
            except LedgerError as exc:
                raise LedgerError(f"line {index + 1} ({change.category}): {exc}") from exc
    except LedgerError:
        savepoint.rollback()
        raise
    savepoint.commit()
    return details


def _changes_out(details: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """A batch's audit details as the write answers echo them: per line the
    category, period, the amount now set (None when it ended or was
    removed), effective_from and the action (added, changed, ended or
    removed)."""
    return [
        {
            "category": d["category"],
            "period": d["period"],
            "amount": None if d.get("removed") else _c(Decimal(d["amount"])),
            "seasonal": "month_amounts" in d,
            "effective_from": date.fromisoformat(d["effective_from"]),
            "action": d["action"],
        }
        for d in details
    ]


def create_budget(
    session: Session,
    *,
    name: str,
    token: ApiToken | None,
    notes: str | None = None,
    starts_on: date | None = None,
    copy_from: str | uuid.UUID | None = None,
    lines: Sequence[LineChange] | None = None,
    activate: bool = False,
) -> dict[str, Any]:
    """Create a budget: blank, or a copy of ``copy_from`` (each copied line
    keeps the version in effect at the new start, re-dated to it, and every
    later dated change), then ``lines`` on top: an undated line given here
    takes effect from the budget's start (January 1 of its year for a yearly
    line), unlike a later edit, which takes effect this month. Not active
    unless ``activate``. A copy starts when its source does unless
    ``starts_on`` is given, so the two compare on the same months. Returns
    ``get_budget``'s payload with its warnings and ``changes`` (what
    ``lines`` did)."""
    _lock(session)
    cleaned = _clean_name(name)
    _check_name_free(session, cleaned)
    today = _today()
    source = resolve_budget(session, copy_from) if copy_from is not None else None
    start = starts_on or (source.starts_on if source is not None else core.month_start(today))
    if start.day != 1:
        raise LedgerError(f"starts_on {start.isoformat()} is not the first of a month")
    budget = Budget(
        name=cleaned,
        notes=_clean_notes(notes),
        starts_on=start,
        is_active=False,
        copied_from_id=source.id if source is not None else None,
        created_by=token.id if token else None,
        updated_by=token.id if token else None,
    )
    session.add(budget)
    _flush(session)
    copied = _copy_lines(session, source, budget, token) if source is not None else 0
    _record(
        session,
        action="budget.create",
        budget=budget,
        token=token,
        after={
            **_audit_shape(budget),
            "copied_from": str(source.id) if source is not None else None,
            "copied_versions": copied,
        },
    )
    details: list[dict[str, Any]] = []
    if lines:
        details = _apply_lines(session, budget, lines, token, creating=True)
        _record(
            session, action="budget.lines", budget=budget, token=token, after={"lines": details}
        )
    if activate:
        _activate(session, budget, token)
    session.refresh(budget)
    return {**get_budget(session, budget), "changes": _changes_out(details)}


def _copy_lines(session: Session, source: Budget, target: Budget, token: ApiToken | None) -> int:
    count = 0
    for line in _load_lines(session, [source.id])[source.id]:
        versions = line.versions
        in_effect = core.version_on(versions, target.starts_on)
        copies: list[core.Version] = []
        if in_effect is not None and in_effect.amount is not None:
            anchor = (
                target.starts_on
                if in_effect.period == core.MONTHLY
                else date(target.starts_on.year, 1, 1)
            )
            copies.append(
                core.Version(anchor, in_effect.period, in_effect.amount, in_effect.month_amounts)
            )
        copies += [v for v in versions if v.effective_from > target.starts_on]
        for version in copies:
            session.add(
                BudgetLine(
                    budget_id=target.id,
                    account_id=line.account.id,
                    effective_from=version.effective_from,
                    period=version.period,
                    amount=version.amount,
                    month_amounts=list(version.month_amounts) if version.month_amounts else None,
                    created_by=token.id if token else None,
                    updated_by=token.id if token else None,
                )
            )
            count += 1
    session.flush()
    return count


_UPDATABLE = {"name", "notes", "active", "archived"}


def update_budget(
    session: Session,
    *,
    budget_id: uuid.UUID,
    changes: dict[str, Any],
    token: ApiToken | None,
) -> dict[str, Any]:
    """Rename, re-note, activate/deactivate, archive/unarchive. Only the
    keys present change (``notes: None`` clears the notes). Activating
    deactivates the previous active budget in the same transaction;
    archiving the active budget leaves none active."""
    unknown = set(changes) - _UPDATABLE
    if unknown:
        raise LedgerError(f"unknown budget fields: {sorted(unknown)}")
    if changes.get("active") is True and changes.get("archived") is True:
        raise LedgerError("an archived budget is never active: send active or archived, not both")
    _lock(session)
    budget = session.get(Budget, budget_id, with_for_update=True)
    if budget is None:
        raise NotFoundError(f"budget {budget_id} not found")
    if changes.get("archived") is False and budget.archived_at is not None:
        # Names are unique among unarchived budgets only, so an archived
        # budget's name may have been reused: restoring into it is refused
        # (409) until this one is renamed, which the same call may do.
        wanted = (
            _clean_name(str(changes["name"])) if changes.get("name") is not None else budget.name
        )
        try:
            _check_name_free(session, wanted, exclude=budget.id)
        except BudgetConflict:
            raise BudgetConflict(
                f"cannot restore: the name {wanted!r} is taken by another budget; rename this "
                "one first (or pass a new name with the restore)"
            ) from None
        if wanted != budget.name:
            # Renamed before it leaves the archive, so the unique index never
            # sees two unarchived budgets with one name.
            renamed_from = _audit_shape(budget)
            budget.name = wanted
            _touch(budget, token)
            _flush(session)
            _record(
                session,
                action="budget.update",
                budget=budget,
                token=token,
                before=renamed_from,
                after=_audit_shape(budget),
            )
        budget.archived_at = None
        _touch(budget, token)
        _flush(session)
        _record(
            session, action="budget.update", budget=budget, token=token, after={"archived": False}
        )
    before = _audit_shape(budget)
    edited = False
    if "name" in changes and changes["name"] is not None:
        cleaned = _clean_name(str(changes["name"]))
        if cleaned != budget.name:
            if budget.archived_at is None:
                _check_name_free(session, cleaned, exclude=budget.id)
            budget.name = cleaned
            edited = True
    if "notes" in changes and _clean_notes(changes["notes"]) != budget.notes:
        budget.notes = _clean_notes(changes["notes"])
        edited = True
    if edited:
        _touch(budget, token)
        _flush(session)
        _record(
            session,
            action="budget.update",
            budget=budget,
            token=token,
            before=before,
            after=_audit_shape(budget),
        )
    if changes.get("active") is True:
        _activate(session, budget, token)
    elif changes.get("active") is False:
        _deactivate(session, budget, token)
    if changes.get("archived") is True and budget.archived_at is None:
        _deactivate(session, budget, token)
        budget.archived_at = _now()
        _touch(budget, token)
        _flush(session)
        _record(
            session, action="budget.archive", budget=budget, token=token, after={"archived": True}
        )
    session.refresh(budget)
    return get_budget(session, budget)


def delete_budget(session: Session, *, budget_id: uuid.UUID, token: ApiToken | None) -> None:
    """Delete a budget and its lines; refused while it is active. A copy
    made from it keeps its lines and loses only the link."""
    _lock(session)
    budget = session.get(Budget, budget_id, with_for_update=True)
    if budget is None:
        raise NotFoundError(f"budget {budget_id} not found")
    if budget.is_active:
        raise LedgerError(
            f"budget {budget.name!r} is active: make another budget active or deactivate it "
            "before deleting it"
        )
    versions = session.execute(
        select(func.count()).select_from(BudgetLine).where(BudgetLine.budget_id == budget.id)
    ).scalar_one()
    _record(
        session,
        action="budget.delete",
        budget=budget,
        token=token,
        before={**_audit_shape(budget), "line_versions": versions},
    )
    session.delete(budget)
    session.flush()


def save_lines(
    session: Session,
    *,
    budget_id: uuid.UUID,
    lines: Sequence[LineChange],
    token: ApiToken | None,
) -> dict[str, Any]:
    """Apply a line batch: only the listed lines change. Atomic; one invalid
    line refuses the call and names it. Returns ``get_budget``'s payload,
    whose ``warnings`` include any over-allocation, and ``changes``: per
    listed line what now applies from when (``_changes_out``)."""
    if not lines:
        raise LedgerError("lines is empty: list at least one line to change")
    budget = session.get(Budget, budget_id, with_for_update=True)
    if budget is None:
        raise NotFoundError(f"budget {budget_id} not found")
    if budget.archived_at is not None:
        raise LedgerError(f"budget {budget.name!r} is archived: unarchive it to edit its lines")
    details = _apply_lines(session, budget, lines, token)
    _touch(budget, token)
    session.flush()
    _record(session, action="budget.lines", budget=budget, token=token, after={"lines": details})
    session.refresh(budget)
    return {**get_budget(session, budget), "changes": _changes_out(details)}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _View:
    kind: str  # month | year | range
    label: str | None
    start: date
    end: date


def _parse_view(period: str | None, start: date | None, end: date | None, today: date) -> _View:
    if start is not None or end is not None:
        if period is not None:
            raise LedgerError("pass period, or start and end, not both")
        if start is None or end is None:
            raise LedgerError("a range needs both start and end")
        if end < start:
            raise LedgerError("end is before start")
        if core.days_between(start, end) > RANGE_MAX_DAYS:
            raise LedgerError(f"a range spans at most {RANGE_MAX_DAYS} days")
        return _View("range", None, start, end)
    if period is None:
        first = core.month_start(today)
        return _View("month", f"{first.year:04d}-{first.month:02d}", first, core.month_end(first))
    value = period.strip()
    try:
        if len(value) == 4 and value.isdigit():
            year = int(value)
            return _View("year", value, date(year, 1, 1), date(year, 12, 31))
        if len(value) == 7 and value[4] == "-" and value[:4].isdigit() and value[5:].isdigit():
            first = date(int(value[:4]), int(value[5:]), 1)
            return _View("month", value, first, core.month_end(first))
    except ValueError:
        pass
    raise LedgerError(f"period must look like YYYY-MM or YYYY, got {period!r}")


_Activity = dict[date, dict[str, Decimal]]


def _activity(session: Session, start: date, end: date) -> tuple[_Activity, dict[str, str]]:
    """Category totals in [start, end] per month (keyed by the month's first
    day; the first and last months hold only the days inside the window) and
    path (raw sign), and each path's type."""
    out: dict[date, dict[str, Decimal]] = defaultdict(dict)
    types: dict[str, str] = {}
    for row in category_totals(session, start=start, end=end, by_month=True):
        bucket = out[row["month"]]
        bucket[row["path"]] = bucket.get(row["path"], core.ZERO) + row["total"]
        types[row["path"]] = row["type"]
    return dict(out), types


@dataclass(frozen=True)
class _Occurrence:
    day: date
    category: str
    amount: Decimal  # the schedule account's leg (negative for money out)


def _scheduled_occurrences(
    session: Session, *, today: date, start: date, end: date
) -> list[_Occurrence]:
    """This window's occurrences still to come of active category schedules:
    the forecast's own enumeration (``schedules.forecast_items``: live
    expected rows, overdue ones included, less those settled pending
    confirmation, plus projected slots; skipped slots excluded), kept to the
    schedules with a category template (a transfer schedule never counts)
    and to rows dated in [start, end]."""
    from purser import schedules as schedules_service

    owned = {
        s.id: s
        for s in session.execute(
            select(Schedule).where(
                Schedule.status == "active",
                Schedule.category_path.is_not(None),
                Schedule.counterparty_account_id.is_(None),
            )
        ).scalars()
    }
    if not owned:
        return []
    accounts = session.execute(
        select(Account).where(Account.id.in_({s.account_id for s in owned.values()}))
    ).scalars()
    out = []
    for account in accounts:
        counted = schedules_service.forecast_items(session, account, today=today, end=end)
        for item in counted.items:
            schedule = owned.get(item.schedule_id) if item.schedule_id is not None else None
            if schedule is None or schedule.account_id != account.id:
                continue
            if start <= item.date <= end:
                out.append(_Occurrence(item.date, str(schedule.category_path), item.amount))
    return out


def _scheduled_for(
    line: _Line,
    occurrences: Sequence[_Occurrence],
    attribution: core.Attribution,
    start: date,
    end: date,
) -> Decimal:
    """What the line still expects from schedules in [start, end], in the
    line's reading (the category leg is the account leg negated): the
    occurrences the line counts by the coverage and carve-out rules, as an
    actual would be (``core.Attribution``)."""
    raw = sum(
        (
            -o.amount
            for o in occurrences
            if start <= o.day <= end
            and line.path in attribution.lines(o.category, core.month_start(o.day))
        ),
        core.ZERO,
    )
    return line.reading(raw)


@dataclass
class _Judged:
    """One line judged on its window, every figure rounded to cents first
    so that each derived figure, total and remainder adds up as shown."""

    line: _Line
    period: str
    window: tuple[date, date]
    placement: core.Placement
    budget: Decimal
    actual: Decimal
    covered: frozenset[date]
    expected_to_date: Decimal | None = None
    scheduled_remaining: Decimal | None = None
    days_remaining: int | None = None
    per_day: Decimal | None = None
    ytd: dict[str, Any] | None = None

    @property
    def left(self) -> Decimal:
        return self.budget - self.actual - (self.scheduled_remaining or core.ZERO)

    @property
    def state(self) -> str:
        return core.line_state(self.budget, self.actual, self.scheduled_remaining, self.line.kind)


def _judge(
    line: _Line,
    budget: Budget,
    *,
    period: str,
    placement: core.Placement,
    window: tuple[date, date],
    budget_window: tuple[date, date],
    actual_raw: Decimal,
    covered: frozenset[date],
    pace_window: tuple[date, date] | None,
    occurrences: Sequence[_Occurrence],
    attribution: core.Attribution,
    today: date,
    per_day: bool,
) -> _Judged:
    versions = line.versions
    judged = _Judged(
        line=line,
        period=period,
        window=window,
        placement=placement,
        budget=_c(core.budget_for_range(versions, *budget_window, budget.starts_on)),
        actual=_c(line.reading(actual_raw)),
        covered=covered,
    )
    if pace_window is not None:
        start, end = pace_window
        judged.scheduled_remaining = _c(_scheduled_for(line, occurrences, attribution, start, end))
        judged.expected_to_date = _c(
            core.budget_for_range(versions, start, today, budget.starts_on)
        )
        judged.days_remaining = core.days_between(today, end)
        left = judged.left
        # What is left to spend per day: an income line has nothing to spend.
        if per_day and line.kind == core.EXPENSE and left > 0 and judged.days_remaining > 0:
            judged.per_day = _c(left / Decimal(judged.days_remaining))
    return judged


def _span(covered: frozenset[date], window: tuple[date, date]) -> dict[str, date | None]:
    span = core.covered_span(covered, *window)
    return {"covered_from": span[0] if span else None, "covered_to": span[1] if span else None}


def _line_row(
    judged: _Judged,
    children: Sequence[_Judged],
    carved: Sequence[str],
    *,
    top_most: bool,
    parent: str | None,
) -> dict[str, Any]:
    line = judged.line
    everything_else = None
    if children:
        rest_budget = judged.budget - sum((c.budget for c in children), _NIL)
        rest_actual = judged.actual - sum((c.actual for c in children), _NIL)
        everything_else = {
            "budget": rest_budget,
            "actual": rest_actual,
            "variance": rest_budget - rest_actual,
        }
    return {
        "category": line.path,
        "category_id": line.account.id,
        "kind": line.kind,
        "period": judged.period,
        "parent": parent,
        "top_most": top_most,
        "carved_from": judged.placement.carved_from,
        "carved_out": list(carved),
        **_span(judged.covered, judged.window),
        "budget": judged.budget,
        "actual": judged.actual,
        "variance": judged.budget - judged.actual,
        "expected_to_date": judged.expected_to_date,
        "vs_expected": (
            judged.actual - judged.expected_to_date if judged.expected_to_date is not None else None
        ),
        "scheduled_remaining": judged.scheduled_remaining,
        "left": judged.left,
        "days_remaining": judged.days_remaining,
        "per_day": judged.per_day,
        "state": judged.state,
        "ytd": judged.ytd,
        "everything_else": everything_else,
    }


def _totals(
    rows: Sequence[dict[str, Any]],
    *,
    paced: bool,
    days: int | None,
    per_day: bool,
    unbudgeted: Decimal | None,
) -> dict[str, Any]:
    """Income and expenses totalled separately over the rows that count in
    totals (``top_most``), with net (income less expenses) for budget and
    actual. Every figure is the sum of the rounded rows, so what is shown
    adds up. ``per_day`` is the expense ``left`` over the days remaining (a
    month view with something left)."""

    def side(kind: str) -> dict[str, Any]:
        counted = [r for r in rows if r["top_most"] and r["kind"] == kind]
        budget = sum((r["budget"] for r in counted), _NIL)
        actual = sum((r["actual"] for r in counted), _NIL)
        scheduled = (
            sum((r["scheduled_remaining"] or _NIL for r in counted), _NIL) if paced else None
        )
        return {
            "budget": budget,
            "actual": actual,
            "variance": budget - actual,
            "scheduled_remaining": scheduled,
            "left": budget - actual - (scheduled or _NIL),
        }

    income = side(core.INCOME)
    expense = side(core.EXPENSE)
    left: Decimal = expense["left"]
    expense["days_remaining"] = days
    expense["per_day"] = _c(left / Decimal(days)) if per_day and days and left > 0 else None
    if unbudgeted is not None:
        expense["actual_with_unbudgeted"] = expense["actual"] + unbudgeted
    return {
        "income": income,
        "expense": expense,
        "net": {
            "budget": income["budget"] - expense["budget"],
            "actual": income["actual"] - expense["actual"],
        },
    }


def _unbudgeted(
    amounts: dict[str, Decimal], types: dict[str, str], subtree: str | None
) -> dict[str, Any]:
    """Expense activity no covering line counts: outside every line's
    subtree, or inside one on days the line has no target (the coverage
    rule). The total is the sum of the rounded categories."""
    rounded = {
        p: _c(amount)
        for p, amount in amounts.items()
        if types.get(p) == "category_expense" and (subtree is None or core.covers(subtree, p))
    }
    rounded = {p: a for p, a in rounded.items() if a != 0}
    largest = sorted(rounded.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        "total": sum(rounded.values(), _NIL),
        "categories": [{"category": p, "actual": a} for p, a in largest[:UNBUDGETED_TOP]],
        "category_count": len(rounded),
        "truncated": len(largest) > UNBUDGETED_TOP,
    }


def _same_period_warnings(
    placements: dict[str, core.Placement], budgets: dict[str, Decimal]
) -> list[dict[str, Any]]:
    """``over_allocated`` for a line whose sub-allocations (same period;
    carved-out lines never count) add up to more than it."""
    warnings = []
    for parent, children in sorted(core.sub_allocations(placements).items()):
        if not children:
            continue
        allocated = core.over_allocated(budgets[parent], (budgets[c] for c in children))
        if allocated is None:
            continue
        warnings.append(
            {
                "code": "over_allocated",
                "category": parent,
                "budget": _c(budgets[parent]),
                "allocated": _c(allocated),
                "message": (
                    f"the lines under {parent} ({', '.join(children)}) add up to "
                    f"{_c(allocated)}, more than its {_c(budgets[parent])}"
                ),
            }
        )
    return warnings


def budget_status(
    session: Session,
    budget: Budget,
    *,
    period: str | None = None,
    start: date | None = None,
    end: date | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Budget against actual for a month (``YYYY-MM``, the default the
    current ledger month), a year (``YYYY``) or a range (``start``/``end``,
    prorated, no pacing). Returns every line row plus totals that are the
    sum of the rounded rows.

    Month view: monthly lines (``lines``) are judged on the month and carry a
    year-to-date budget, actual and variance (January 1 to the month's end);
    yearly lines (``yearly_lines``) are judged on the year to date: the
    year's budget against the actual from January 1 to the month's end. Year
    view: every line over the year. Pacing (``expected_to_date``,
    ``scheduled_remaining``, ``left``, ``per_day``) appears only when the
    period holds the ledger day; ``per_day`` only in the month view.

    The coverage rule: a line's actual counts only in the months it has a
    target in effect; a row judged on less than its window names the span
    (``covered_from``, ``covered_to``), and its subtree's activity outside it
    is unbudgeted. The carve-out rule: a line whose period differs from its
    nearest budgeted ancestor's is judged on its own (``carved_from``), counts
    as top-most, and leaves the ancestor's actual and scheduled bills
    (``carved_out``). ``category`` keeps the lines and the unbudgeted
    spending inside a subtree, and reports the line that covers the subtree
    from above, if any, as ``covering_line`` (its activity inside the
    subtree, against the ancestor's own budget)."""
    today = _today()
    view = _parse_view(period, start, end, today)
    subtree = check_path(category) if category is not None else None
    starts_on = budget.starts_on
    paced = view.kind != "range" and view.start <= today <= view.end
    lines = _load_lines(session, [budget.id])[budget.id]
    month_view = view.kind == "month"

    # The view's lines, their period in it, and the months they cover. In
    # month view the placement reads the month itself, while coverage spans
    # the year (the year to date, and a yearly line's bills to come).
    year_window = (core.year_start(view.start), core.year_end(view.start))
    span = year_window if month_view else (view.start, view.end)
    present: dict[str, _Line] = {}
    periods: dict[str, str] = {}
    for line in lines:
        found = (
            core.period_on(line.versions, view.start, starts_on)
            if month_view
            else core.period_in_range(line.versions, view.start, view.end, starts_on)
        )
        if found is not None:
            present[line.path] = line
            periods[line.path] = found
    covered = {
        path: core.coverage(line.versions, span[0], span[1], starts_on)
        for path, line in present.items()
    }
    placement_cover = {path: frozenset({view.start}) for path in present} if month_view else covered
    placements = core.place(periods, placement_cover)
    attribution = core.Attribution(placements, covered)

    activity_start = core.year_start(view.start) if month_view else view.start
    activity, types = _activity(session, activity_start, view.end)
    window_actual, window_unbudgeted = core.allocate(
        activity, placements, covered, months=[view.start] if month_view else None
    )
    ytd_actual = core.allocate(activity, placements, covered)[0] if month_view else {}

    occurrences: list[_Occurrence] = []
    if paced and present:
        has_yearly = month_view and any(p == core.YEARLY for p in periods.values())
        occ_start, occ_end = year_window if has_yearly else (view.start, view.end)
        occurrences = _scheduled_occurrences(session, today=today, start=occ_start, end=occ_end)

    judged: dict[str, _Judged] = {}
    for path, line in present.items():
        line_period = periods[path]
        # A yearly line in month view: the whole year's budget against the
        # actual from January 1 to the month's end, paced on the year.
        yearly_in_month = month_view and line_period == core.YEARLY
        window = year_window if yearly_in_month else (view.start, view.end)
        judged[path] = _judge(
            line,
            budget,
            period=line_period,
            placement=placements[path],
            window=(year_window[0], view.end) if yearly_in_month else window,
            budget_window=window,
            actual_raw=ytd_actual[path] if yearly_in_month else window_actual[path],
            covered=covered[path],
            pace_window=window if paced else None,
            occurrences=occurrences,
            attribution=attribution,
            today=today,
            per_day=month_view and line_period == core.MONTHLY,
        )
        if month_view:
            ytd_window = (year_window[0], view.end)
            ytd_budget = _c(core.budget_for_range(line.versions, *ytd_window, starts_on))
            ytd_value = _c(line.reading(ytd_actual[path]))
            judged[path].ytd = {
                "budget": ytd_budget,
                "actual": ytd_value,
                "variance": ytd_budget - ytd_value,
                **_span(frozenset(m for m in covered[path] if m <= view.start), ytd_window),
            }

    # The rows a filter keeps: lines inside the subtree. A line whose parent
    # lies outside it counts as top-most in this view.
    own = [p for p in present if subtree is None or core.covers(subtree, p)]
    own_set = set(own)
    subs = core.sub_allocations(placements)
    carved = core.carved_out_of(placements)

    def row_for(path: str) -> dict[str, Any]:
        placement = placements[path]
        parent = placement.parent if placement.parent in own_set else None
        return _line_row(
            judged[path],
            [judged[c] for c in subs[path]],
            carved[path],
            top_most=parent is None,
            parent=parent,
        )

    in_year_group = {p for p in own if month_view and periods[p] == core.YEARLY}
    monthly_rows = [row_for(p) for p in sorted(own) if p not in in_year_group]
    yearly_rows = [row_for(p) for p in sorted(own) if p in in_year_group]

    covering_line = None
    if subtree is not None:
        above = [p for p in present if p != subtree and core.covers(p, subtree)]
        if above:
            holder = max(above, key=lambda p: p.count("."))
            limited = core.allocate(
                activity,
                placements,
                covered,
                months=[view.start] if month_view and periods[holder] == core.MONTHLY else None,
                within=subtree,
            )[0][holder]
            full = row_for(holder)
            covering_line = {
                "category": holder,
                "category_id": present[holder].account.id,
                "kind": present[holder].kind,
                "period": periods[holder],
                "budget": full["budget"],
                "actual": _c(present[holder].reading(limited)),
                "line_actual": full["actual"],
                "left": full["left"],
                "state": full["state"],
            }

    unbudgeted = _unbudgeted(window_unbudgeted, types, subtree)
    totals = _totals(
        monthly_rows,
        paced=paced,
        days=core.days_between(today, view.end) if paced else None,
        per_day=month_view,
        unbudgeted=unbudgeted["total"],
    )
    yearly_totals = (
        _totals(
            yearly_rows,
            paced=paced,
            days=core.days_between(today, year_window[1]) if paced else None,
            per_day=False,
            unbudgeted=None,
        )
        if month_view
        else None
    )

    shown = {p for p in own}
    warnings = [
        w
        for w in _same_period_warnings(placements, {p: j.budget for p, j in judged.items()})
        if w["category"] in shown
    ]
    every = monthly_rows + yearly_rows
    counts = {
        "lines": len(every),
        "over": sum(1 for r in every if r["state"] == core.STATE_OVER),
        "projected_over": sum(1 for r in every if r["state"] == core.STATE_PROJECTED_OVER),
        "above_plan": sum(1 for r in every if r["state"] == core.STATE_ABOVE_PLAN),
    }
    out = {
        "budget": _header(budget),
        "view": view.kind,
        "period": view.label,
        "start": view.start,
        "end": view.end,
        "ledger_day": today,
        "paced": paced,
        "prorated": view.kind == "range",
        "category": subtree,
        "lines": monthly_rows,
        "yearly_lines": yearly_rows,
        "covering_line": covering_line,
        "totals": totals,
        "yearly_totals": yearly_totals,
        "unbudgeted": unbudgeted,
        # Never spending (decision 182): beside the totals, never in them.
        "balance_adjustments": balance_adjustments(
            session, start=view.start, end=view.end, subtree=subtree
        ),
        "warnings": warnings,
        "counts": counts,
    }
    out["headline"] = _headline(view, totals, monthly_rows, paced, covering_line)
    return out


def _money(value: Decimal) -> str:
    return str(_c(value))


def _headline(
    view: _View,
    totals: dict[str, Any],
    rows: Sequence[dict[str, Any]],
    paced: bool,
    covering_line: dict[str, Any] | None = None,
) -> str:
    """One sentence over the expense lines judged on the view's period, e.g.
    ``2026-11: 3210.00 of 5400.00 spent, 640.00 in scheduled bills to come,
    1550.00 left (86.11 a day for 18 days); 2 lines over.``"""
    label = view.label or f"{view.start.isoformat()} to {view.end.isoformat()} (prorated)"
    expense = totals["expense"]
    expense_rows = [r for r in rows if r["kind"] == core.EXPENSE]
    if not expense_rows:
        if covering_line is not None:
            return (
                f"{label}: {covering_line['actual']} in this category, inside the line on "
                f"{covering_line['category']} ({covering_line['line_actual']} of "
                f"{covering_line['budget']} for the whole line)."
            )
        return f"{label}: no expense lines in this budget for the period."
    parts = [f"{label}: {expense['actual']} of {expense['budget']} spent"]
    left: Decimal = expense["left"]
    if paced and expense["scheduled_remaining"] is not None and expense["scheduled_remaining"] != 0:
        parts.append(f"{expense['scheduled_remaining']} in scheduled bills to come")
    if left >= 0:
        tail = f"{_money(left)} left"
        if paced and expense.get("per_day") is not None:
            days = expense["days_remaining"]
            tail += f" ({expense['per_day']} a day for {days} day{'s' if days != 1 else ''})"
        parts.append(tail)
    else:
        parts.append(f"{_money(-left)} over")
    over = sum(1 for r in expense_rows if r["state"] == core.STATE_OVER)
    projected = sum(1 for r in expense_rows if r["state"] == core.STATE_PROJECTED_OVER)
    tail = "no lines over" if over == 0 else f"{over} line{'s' if over != 1 else ''} over"
    if projected:
        tail += f", {projected} projected to go over"
    return ", ".join(parts) + f"; {tail}."


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


def budget_history(session: Session, budget: Budget, *, months: int = 12) -> dict[str, Any]:
    """Monthly budget against actual for the ``months`` months ending with
    the current ledger month (which is ``partial``), oldest first: totals per
    month over the lines that count as top-most that month (a yearly line
    prorated by days, a carved-out line beside its ancestor), and each
    line's own series. The coverage and carve-out rules apply month by
    month, as in ``budget_status``: a month a line has no target in is not
    ``covered`` and counts none of its activity. Totals are the sums of the
    rounded series points."""
    if isinstance(months, bool) or not 1 <= months <= HISTORY_MAX_MONTHS:
        raise LedgerError(f"months must be 1..{HISTORY_MAX_MONTHS}, got {months}")
    today = _today()
    last = core.month_start(today)
    first = core.add_months(last, -(months - 1))
    month_list = [core.add_months(first, i) for i in range(months)]
    activity, _ = _activity(session, first, core.month_end(last))
    lines = _load_lines(session, [budget.id])[budget.id]
    series: dict[str, list[dict[str, Any]]] = {line.path: [] for line in lines}
    parents: dict[str, str | None] = {}
    totals_out = []
    for month in month_list:
        end = core.month_end(month)
        periods = {
            line.path: found
            for line in lines
            if (found := core.period_on(line.versions, month, budget.starts_on)) is not None
        }
        cover = {path: frozenset({month}) for path in periods}
        placements = core.place(periods, cover)
        actual, _ = core.allocate(activity, placements, cover, months=[month])
        sums = {core.INCOME: [_NIL, _NIL], core.EXPENSE: [_NIL, _NIL]}
        for line in lines:
            in_effect = line.path in periods
            point_budget = _c(core.budget_for_range(line.versions, month, end, budget.starts_on))
            point_actual = _c(line.reading(actual[line.path])) if in_effect else _c(core.ZERO)
            series[line.path].append(
                {
                    "month": _label(month),
                    "budget": point_budget,
                    "actual": point_actual,
                    "covered": in_effect,
                }
            )
            if in_effect:
                parents[line.path] = placements[line.path].parent
                if placements[line.path].top_most:
                    sums[line.kind][0] += point_budget
                    sums[line.kind][1] += point_actual
        income, expense = sums[core.INCOME], sums[core.EXPENSE]
        totals_out.append(
            {
                "month": _label(month),
                "partial": month == last,
                "income": {"budget": income[0], "actual": income[1]},
                "expense": {"budget": expense[0], "actual": expense[1]},
                "net": {"budget": income[0] - expense[0], "actual": income[1] - expense[1]},
            }
        )
    return {
        "budget": _header(budget),
        "months": totals_out,
        "lines": [
            {
                "category": line.path,
                "kind": line.kind,
                "parent": parents.get(line.path),
                "series": series[line.path],
            }
            for line in lines
            if line.path in parents
        ],
    }


def _label(month: date) -> str:
    return f"{month.year:04d}-{month.month:02d}"


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


def _first_activity(session: Session) -> date | None:
    from_where, params = category_legs()
    first: date | None = session.execute(text(f"SELECT MIN(t.date) {from_where}"), params).scalar()
    return first


def _ancestors(path: str) -> list[str]:
    labels = path.split(".")
    return [".".join(labels[:depth]) for depth in range(1, len(labels) + 1)]


def suggest_budget(
    session: Session, *, lookback_months: int = 12, category: str | None = None
) -> dict[str, Any]:
    """Per-category facts from history for proposing a budget, and the
    ``suggested`` period and amount (decision 143's rule, amended in the
    #706 fix round: monthly at the median when active in more than half of
    the complete months, else yearly).

    One row per category (at any level, its figures covering its subtree, so
    a parent row includes its children: ``rollup``) with activity in the
    lookback or an active schedule in its subtree. Complete calendar months
    only: the current month is excluded, and history starts with the first
    month that begins on or after the first activity (a partial first month
    is not complete); months without activity count as zero. The yearly
    figure reads the last twelve complete months whatever the lookback
    (``trailing_months`` fewer when history is shorter; the suggestion then
    annualizes it). ``note`` says plainly when there is no complete month
    yet. Expense rows read spending positive, income rows money received
    positive. Largest first."""
    if isinstance(lookback_months, bool) or not LOOKBACK_MIN <= lookback_months <= LOOKBACK_MAX:
        raise LedgerError(
            f"lookback_months must be {LOOKBACK_MIN}..{LOOKBACK_MAX}, got {lookback_months}"
        )
    subtree = check_path(category) if category is not None else None
    today = _today()
    first_activity = _first_activity(session)
    months = core.complete_months(lookback_months, today, first_activity)
    # The yearly figure reads the last twelve complete months whatever the
    # lookback (fewer when history is shorter, and then it is annualized).
    read = core.complete_months(max(lookback_months, 12), today, first_activity)
    index = {month: i for i, month in enumerate(read)}
    width = len(read)
    lookback_from = width - len(months)
    totals: dict[str, list[Decimal]] = defaultdict(lambda: [core.ZERO] * width)
    active: dict[str, list[bool]] = defaultdict(lambda: [False] * width)
    if read:
        for row in category_totals(
            session, start=read[0], end=core.month_end(read[-1]), by_month=True
        ):
            slot = index[row["month"]]
            for ancestor in _ancestors(row["path"]):
                totals[ancestor][slot] += row["total"]
                if row["count"]:
                    active[ancestor][slot] = True
    from purser import schedules as schedules_service

    scheduled: dict[str, Decimal] = defaultdict(lambda: core.ZERO)
    has_schedule: set[str] = set()
    for schedule in session.execute(
        select(Schedule).where(
            Schedule.status == "active",
            Schedule.category_path.is_not(None),
            Schedule.counterparty_account_id.is_(None),
        )
    ).scalars():
        # The category leg is the account leg negated: spending positive.
        category_leg = -schedules_service.instance_amount(session, schedule)
        monthly = schedules_service.monthly_cost(schedule.rrule, category_leg)
        for ancestor in _ancestors(str(schedule.category_path)):
            scheduled[ancestor] += monthly
            has_schedule.add(ancestor)
    categories = list(
        session.execute(
            select(Account).where(
                Account.is_virtual.is_(True), Account.type.in_(ledger_service.CATEGORY_TYPES)
            )
        ).scalars()
    )
    known = {str(a.path) for a in categories}
    included = [
        a
        for a in categories
        if (subtree is None or core.covers(subtree, str(a.path)))
        and (any(active.get(str(a.path), [])[lookback_from:]) or str(a.path) in has_schedule)
    ]
    rolled = {anc for a in included for anc in _ancestors(str(a.path))[:-1]}
    rows: list[dict[str, Any]] = []
    for account in included:
        path = str(account.path)
        income = account.type == "category_income"
        read_totals = [-v if income else v for v in totals.get(path, [core.ZERO] * width)]
        floor = scheduled.get(path, core.ZERO)
        facts = core.history_facts(
            read_totals[lookback_from:],
            active.get(path, [False] * width)[lookback_from:],
            -floor if income else floor,
            trailing=read_totals[-12:],
        )
        suggested = core.suggest(facts)
        parent = path.rsplit(".", 1)[0] if "." in path else None
        rows.append(
            {
                "category": path,
                "category_id": account.id,
                "kind": core.INCOME if income else core.EXPENSE,
                "depth": path.count(".") + 1,
                "parent": parent if parent in known else None,
                "rollup": path in rolled,
                "months_active": facts.months_active,
                "total": _c(facts.total),
                "mean": _c(facts.mean),
                "median": _c(facts.median),
                "low": _c(facts.low),
                "high": _c(facts.high),
                "trailing_12_total": _c(facts.trailing_12_total),
                "trailing_months": facts.trailing_months,
                "scheduled_monthly": _c(facts.scheduled_monthly),
                "suggested": (
                    {
                        "period": suggested.period,
                        "amount": suggested.amount,
                        "basis": suggested.basis,
                    }
                    if suggested is not None
                    else None
                ),
            }
        )
    rows.sort(key=lambda r: (-Decimal(r["total"]), str(r["category"])))
    note = None
    if not months:
        note = (
            "no complete month of history yet: a month counts once it has ended and "
            "history covers it from its first day"
            + (", so only scheduled amounts can be suggested" if rows else "")
        )
    return {
        "lookback_months": lookback_months,
        "months": len(months),
        "start": months[0] if months else None,
        "end": core.month_end(months[-1]) if months else None,
        "category": subtree,
        "note": note,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Events: the daily check (budget.threshold)
# ---------------------------------------------------------------------------

THRESHOLD_EVENT = "budget.threshold"
# The states that alert, in rising order: projected over, then over.
THRESHOLD_LEVELS = (core.STATE_PROJECTED_OVER, core.STATE_OVER)
# The previous month (and, in January, the previous year) is checked again
# for this many days into the new one: card rows dated the last days of a
# month post a few days later, and a month that went over that way would
# otherwise never alert. The pending re-match window has the same width.
LATE_POSTING_DAYS = 7


def threshold_key(category_id: uuid.UUID, period: str, level: str) -> str:
    """The ``budget.threshold`` dedup key: the category (its account id, which
    survives a rename or a move), the line's period (``YYYY-MM`` or ``YYYY``)
    and the level. No budget id: making another budget active does not
    report again what the household already heard about a category, period
    and level (decision 145)."""
    return f"{category_id}:{period}:{level}"


def _threshold_rows(
    session: Session, budget: Budget, today: date
) -> list[tuple[str, dict[str, Any]]]:
    """``(period, row)`` for every expense line the check judges: the current
    month's view (monthly lines on the month, yearly lines on the year, both
    paced), and in the first ``LATE_POSTING_DAYS`` of a month the previous
    month's view too (a closed period: only ``over`` can show there)."""
    periods: list[str | None] = [None]
    if today.day <= LATE_POSTING_DAYS:
        periods.append(_label(core.add_months(core.month_start(today), -1)))
    out: list[tuple[str, dict[str, Any]]] = []
    for period in periods:
        status = budget_status(session, budget, period=period)
        month = str(status["period"])
        for row in [*status["lines"], *status["yearly_lines"]]:
            if row["kind"] != core.EXPENSE:
                continue  # more income than planned is not an alert
            out.append((month if row["period"] == core.MONTHLY else month[:4], row))
    return out


def emit_thresholds(session: Session) -> int:
    """``budget.threshold`` for the active budget's expense lines that are
    ``projected_over`` or ``over``: once per line, period and level
    (``threshold_key``), so a line that is projected over and later goes over
    fires once for each, and a re-run is silent. A line already reported
    ``over`` for a period is not reported ``projected_over`` for it later
    (a refund that brings it back under its scheduled bills). Sub-allocations
    fire in their own right. No active budget: nothing. A status read never
    emits; only this check does. Returns how many events it emitted."""
    budget = session.execute(select(Budget).where(Budget.is_active)).scalar_one_or_none()
    if budget is None:
        return 0
    emitted = 0
    for period, row in _threshold_rows(session, budget, _today()):
        level = row["state"]
        if level not in THRESHOLD_LEVELS:
            continue
        category_id = row["category_id"]
        if level == core.STATE_PROJECTED_OVER:
            already_over = session.execute(
                select(Event.id)
                .where(
                    Event.type == THRESHOLD_EVENT,
                    Event.dedup_key == threshold_key(category_id, period, core.STATE_OVER),
                )
                .limit(1)
            ).first()
            if already_over is not None:
                continue
        scheduled = row["scheduled_remaining"]
        if events.emit_once(
            session,
            type_=THRESHOLD_EVENT,
            dedup_key=threshold_key(category_id, period, level),
            entity_type="budget",
            entity_id=budget.id,
            payload={
                "budget_id": str(budget.id),
                "category": row["category"],
                "period": period,
                "level": level,
                "budget": str(row["budget"]),
                "actual": str(row["actual"]),
                # A closed period has nothing still to come.
                "scheduled_remaining": str(scheduled if scheduled is not None else _c(core.ZERO)),
            },
        ):
            emitted += 1
    return emitted


def threshold_check_job() -> None:
    """The daily ``budgets.threshold_check`` job (07:25 UTC)."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        emit_thresholds(session)
        session.commit()
