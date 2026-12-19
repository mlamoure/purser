"""Read-side aggregates: account balances, category rollups, spending
summaries and spending baselines."""

import calendar
import uuid
from dataclasses import dataclass
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import clock
from purser.ledger.accounts import BALANCE_ADJUSTMENTS_PATH, CATEGORY_TYPES, REAL_TYPES
from purser.ledger.errors import LedgerError, check_path
from purser.models import Payee, Posting, Transaction

# Path-based reports read CATEGORIES only: a system virtual account
# (equity.securities, the other side of a securities trade's cash, decision
# 90) shares the tree but is never spending or income, whatever subtree a
# caller names.
_CATEGORY_ONLY = "a.type IN ({})".format(", ".join(f"'{t}'" for t in sorted(CATEGORY_TYPES)))

# The one balance-adjustments category (decision 182): a reconcile's
# difference and the lines a file import names balance-only. It corrects the
# record of a balance, so it is never spending or income: every report here
# leaves its subtree out, unless the caller asks for that subtree itself, and
# the ones a person reads it beside show it on its own line
# (``balance_adjustments``), never silently dropped.
_NOT_BALANCE = f"NOT (a.path <@ CAST('{BALANCE_ADJUSTMENTS_PATH}' AS ltree))"


@dataclass(frozen=True)
class PostingAccountFilters:
    """The real account that owns a category posting. None leaves an inclusion
    unrestricted. An empty inclusion matches nothing, and exclusions win."""

    include_accounts: tuple[uuid.UUID, ...] | None = None
    exclude_accounts: tuple[uuid.UUID, ...] = ()
    include_account_types: tuple[str, ...] | None = None
    exclude_account_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        invalid = set((self.include_account_types or ()) + self.exclude_account_types) - REAL_TYPES
        if invalid:
            raise LedgerError(f"Unknown real account types: {', '.join(sorted(invalid))}")

    @property
    def active(self) -> bool:
        return (
            self.include_accounts is not None
            or self.include_account_types is not None
            or bool(self.exclude_accounts or self.exclude_account_types)
        )

    def add_conditions(self, conditions: list[str], params: dict[str, Any]) -> None:
        if not self.active:
            return
        if self.include_accounts == () or self.include_account_types == ():
            conditions.append("FALSE")
            return

        # A split's own account survives reversal and settlement. Every other
        # categorized row has one real leg, except a loan payment with a
        # categorized remainder, whose larger cash leg paid that expense.
        owner = (
            "COALESCE(t.split_account_id, ("
            "SELECT bank.account_id FROM postings bank "
            "JOIN accounts real ON real.id = bank.account_id AND NOT real.is_virtual "
            "WHERE bank.transaction_id = t.id AND bank.currency = p.currency "
            "ORDER BY abs(bank.amount) DESC, bank.account_id LIMIT 1))"
        )
        matches = ["NOT owner.is_virtual", f"owner.id = {owner}"]
        for key, values, column, cast_as, operator in (
            ("include_accounts", self.include_accounts, "id", "uuid[]", "= ANY"),
            ("exclude_accounts", self.exclude_accounts, "id", "uuid[]", "<> ALL"),
            ("include_account_types", self.include_account_types, "type", "text[]", "= ANY"),
            ("exclude_account_types", self.exclude_account_types, "type", "text[]", "<> ALL"),
        ):
            if values:
                matches.append(f"owner.{column} {operator}(CAST(:{key} AS {cast_as}))")
                params[key] = list(values)
        conditions.append(f"EXISTS (SELECT 1 FROM accounts owner WHERE {' AND '.join(matches)})")


def _within_balance(subtree: str | None) -> bool:
    """Whether a report limited to ``subtree`` asks for the balance-
    adjustments category itself (or a part of it)."""
    return subtree is not None and (
        subtree == BALANCE_ADJUSTMENTS_PATH or subtree.startswith(BALANCE_ADJUSTMENTS_PATH + ".")
    )


def _covers_balance(subtree: str | None) -> bool:
    """Whether a report over ``subtree`` (None: every expense category)
    would hold the balance-adjustments category if it counted it."""
    return subtree is None or BALANCE_ADJUSTMENTS_PATH.startswith(subtree + ".")


def balance_adjustments(
    session: Session,
    *,
    start: date_type | None = None,
    end: date_type | None = None,
    subtree: str | None = None,
    account_filters: PostingAccountFilters = PostingAccountFilters(),
) -> dict[str, Any] | None:
    """The balance-adjustments category's own line beside a report over
    ``subtree`` (None: spending as a whole) in [start, end]: ``category``,
    ``total`` (raw posting sign, expense-positive like the report) and
    ``transaction_count``. None when the report's subtree could not hold it
    or names it itself (then it is the report)."""
    if not _covers_balance(subtree) or _within_balance(subtree):
        return None
    conditions = [
        "a.is_virtual",
        _CATEGORY_ONLY,
        f"a.path <@ CAST('{BALANCE_ADJUSTMENTS_PATH}' AS ltree)",
        "t.status IN ('pending', 'posted')",
    ]
    params: dict[str, Any] = {}
    if start is not None:
        conditions.append("t.date >= :start")
        params["start"] = start
    if end is not None:
        conditions.append("t.date <= :end")
        params["end"] = end
    account_filters.add_conditions(conditions, params)
    row = session.execute(
        text(
            "SELECT COALESCE(SUM(p.amount), 0) AS total, COUNT(DISTINCT t.id) AS tx_count "
            "FROM postings p JOIN accounts a ON a.id = p.account_id "
            "JOIN transactions t ON t.id = p.transaction_id "
            f"WHERE {' AND '.join(conditions)}"
        ),
        params,
    ).one()
    return {
        "category": BALANCE_ADJUSTMENTS_PATH,
        "total": Decimal(row.total),
        "transaction_count": row.tx_count,
    }


def account_balances(
    session: Session, account_ids: list[uuid.UUID] | None = None
) -> dict[uuid.UUID, Decimal]:
    """SUM(postings) per account over pending+posted transactions."""
    stmt = (
        select(Posting.account_id, func.coalesce(func.sum(Posting.amount), 0))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(Transaction.status.in_(["pending", "posted"]))
        .group_by(Posting.account_id)
    )
    if account_ids is not None:
        stmt = stmt.where(Posting.account_id.in_(account_ids))
    return {row[0]: Decimal(row[1]) for row in session.execute(stmt)}


def category_legs(
    *,
    subtree: str | None = None,
    start: date_type | None = None,
    end: date_type | None = None,
    expense_only: bool = False,
    account_filters: PostingAccountFilters = PostingAccountFilters(),
) -> tuple[str, dict[str, Any]]:
    """The ONE definition of "category activity" every spending report reads
    (``category_rollup``, ``spending_summary``, budget actuals, #706): the
    ``FROM ... WHERE`` over category-leg postings of ``pending`` and
    ``posted`` transactions dated in [start, end], aliased ``p`` (postings),
    ``a`` (accounts) and ``t`` (transactions), with its bind parameters.

    Categories only (a system virtual account is never spending or income);
    ``subtree`` limits to ``path <@ subtree`` (the caller validates it);
    ``expense_only`` limits to expense categories. A transfer has no
    category leg, so it never counts. Expense legs read positive for
    spending, income legs negative for money received. The balance-
    adjustments category is left out (decision 182) unless ``subtree`` is
    that category or inside it."""
    conditions = [
        "a.is_virtual",
        "a.type = 'category_expense'" if expense_only else _CATEGORY_ONLY,
        "t.status IN ('pending', 'posted')",
    ]
    if not _within_balance(subtree):
        conditions.append(_NOT_BALANCE)
    params: dict[str, Any] = {}
    if subtree is not None:
        conditions.append("a.path <@ CAST(:subtree AS ltree)")
        params["subtree"] = subtree
    if start is not None:
        conditions.append("t.date >= :start")
        params["start"] = start
    if end is not None:
        conditions.append("t.date <= :end")
        params["end"] = end
    account_filters.add_conditions(conditions, params)
    from_where = (
        "FROM postings p "
        "JOIN accounts a ON a.id = p.account_id "
        "JOIN transactions t ON t.id = p.transaction_id "
        f"WHERE {' AND '.join(conditions)}"
    )
    return from_where, params


def category_totals(
    session: Session,
    *,
    start: date_type,
    end: date_type,
    by_month: bool = False,
) -> list[dict[str, Any]]:
    """Category activity in [start, end] per category path (and per month
    when ``by_month``): ``path``, ``type``, ``month`` (the month's first day,
    or None), ``total`` (raw posting sign) and ``count`` (transactions).
    Same conditions as ``spending_summary`` (``category_legs``), so a
    subtree's sum here equals that report's ``grand_total``."""
    from_where, params = category_legs(start=start, end=end)
    month_expr = "date_trunc('month', t.date)::date" if by_month else "NULL::date"
    rows = session.execute(
        text(
            f"SELECT a.path::text AS path, a.type AS type, {month_expr} AS month, "
            "SUM(p.amount) AS total, COUNT(DISTINCT t.id) AS tx_count "
            f"{from_where} GROUP BY 1, 2, 3"
        ),
        params,
    ).all()
    return [
        {
            "path": r.path,
            "type": r.type,
            "month": r.month,
            "total": Decimal(r.total),
            "count": r.tx_count,
        }
        for r in rows
    ]


def category_rollup(
    session: Session,
    *,
    subtree: str,
    start: date_type | None = None,
    end: date_type | None = None,
) -> dict[str, Any]:
    """Spending rollup for a category subtree — ONE indexed ltree query."""
    from_where, params = category_legs(subtree=check_path(subtree), start=start, end=end)
    row = session.execute(
        text(
            "SELECT COALESCE(SUM(p.amount), 0) AS total, COUNT(DISTINCT t.id) AS tx_count "
            f"{from_where}"
        ),
        params,
    ).one()
    return {
        "path": subtree,
        "total": Decimal(row.total),
        "transaction_count": row.tx_count,
        "balance_adjustments": balance_adjustments(session, start=start, end=end, subtree=subtree),
    }


def _payee_labels(session: Session, payee_ids: list[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    """Decrypt payee names for a set of payee_id skeleton UUIDs → display labels
    (#137). NULL ids are the caller's '(none)' bucket and are skipped here."""
    ids = {pid for pid in payee_ids if pid is not None}
    if not ids:
        return {}
    return {
        row.id: row.name
        for row in session.execute(select(Payee.id, Payee.name).where(Payee.id.in_(ids)))
    }


def spending_summary(
    session: Session,
    *,
    group_by: str,
    start: date_type | None = None,
    end: date_type | None = None,
    category_subtree: str | None = None,
    limit: int = 20,
    rollup: bool = False,
    account_filters: PostingAccountFilters = PostingAccountFilters(),
    with_adjustments: bool = True,
) -> dict[str, Any]:
    """Server-side group-by so agents never sum rows in-context (DESIGN §10).

    ``with_adjustments=False`` skips the balance-adjustments line (None) for
    a caller that reads it from another summary (the spending chart read).

    Sums category-leg postings (expense categories positive by convention)
    grouped by category path, payee, or month. Returns the top `limit` groups
    plus `grand_total` (SUM over ALL matching postings, never truncated) and
    `truncated` — so callers never sum groups themselves.

    group_by=payee regroups on the plaintext payee_id skeleton and decrypts the
    labels app-side (#137): the payee name is encrypted, so it can't be a SQL
    grouping key. Payee-less rows collapse to a single '(none)' group (a small
    documented change — each distinct description was formerly its own group).

    ``rollup`` (category grouping only; REST ``GET /spending/summary``, #819)
    groups by the subtree's direct children instead of each category path:
    top-level categories without a subtree, one level below it with one (the
    grouping baseline mode uses). The conditions and ``grand_total`` are the
    same either way. ``group_count`` counts every matching group, before
    ``limit``.
    """
    if group_by not in ("category", "payee", "month"):
        raise LedgerError("group_by must be category | payee | month")
    if category_subtree is not None:
        check_path(category_subtree)
    by_payee = group_by == "payee"
    if by_payee:
        key_expr = "t.payee_id"
        # NULL payee_id is one '(none)' group — COUNT(DISTINCT payee_id) would
        # drop it, so coalesce to a sentinel string for the group count.
        group_count_expr = "COUNT(DISTINCT COALESCE(t.payee_id::text, '(none)'))"
    else:
        if group_by == "category" and rollup:
            key_expr = _child_key_expr(session, category_subtree)
        else:
            key_expr = {"category": "a.path::text", "month": "to_char(t.date, 'YYYY-MM')"}[group_by]
        group_count_expr = f"COUNT(DISTINCT {key_expr})"
    from_where, params = category_legs(
        subtree=category_subtree,
        start=start,
        end=end,
        expense_only=category_subtree is None,
        account_filters=account_filters,
    )
    # Grand total over ALL matching postings — same conditions, no limit — so
    # a truncated group list never yields a wrong "how much did I spend" sum.
    grand = session.execute(
        text(
            "SELECT COALESCE(SUM(p.amount), 0) AS grand_total, "
            f"{group_count_expr} AS group_count {from_where}"
        ),
        params,
    ).one()
    order = "1" if group_by == "month" else "2 DESC"
    rows = session.execute(
        text(
            f"SELECT {key_expr} AS key, SUM(p.amount) AS total, COUNT(DISTINCT t.id) AS tx_count "
            f"{from_where} GROUP BY 1 ORDER BY {order} LIMIT :limit"
        ),
        {**params, "limit": limit},
    ).all()
    if by_payee:
        labels = _payee_labels(session, [r.key for r in rows])
        groups = [
            {
                "key": labels.get(r.key, "(none)"),
                "total": Decimal(r.total),
                "transaction_count": r.tx_count,
            }
            for r in rows
        ]
    else:
        groups = [
            {"key": r.key, "total": Decimal(r.total), "transaction_count": r.tx_count} for r in rows
        ]
    return {
        "groups": groups,
        "grand_total": Decimal(grand.grand_total),
        "group_count": grand.group_count,
        "truncated": grand.group_count > len(groups),
        # Not spending (decision 182): on its own line, outside grand_total.
        "balance_adjustments": (
            balance_adjustments(
                session,
                start=start,
                end=end,
                subtree=category_subtree,
                account_filters=account_filters,
            )
            if with_adjustments
            else None
        ),
    }


def _child_key_expr(session: Session, category_subtree: str | None) -> str:
    """The SQL grouping key that rolls a category path up to the subtree's
    direct children: the first two labels without a subtree (``expenses.dining``),
    one label below the subtree with one. A posting on the subtree's own root
    keeps the root as its key. The caller has validated the subtree."""
    depth = 2
    if category_subtree is not None:
        depth_row = session.execute(
            text("SELECT nlevel(CAST(:subtree AS ltree)) AS n"), {"subtree": category_subtree}
        ).one()
        depth = int(depth_row.n) + 1
    return f"subltree(a.path, 0, LEAST(nlevel(a.path), {depth}))::text"


def category_labels(session: Session, paths: list[str]) -> dict[str, dict[str, Any]]:
    """Each category path's display ``name`` and whether it has child
    categories (``has_children``), for the paths given: what a report needs
    to label its category groups and offer a drill (#819)."""
    if not paths:
        return {}
    rows = session.execute(
        text(
            "SELECT a.path::text AS path, a.name AS name, EXISTS ("
            "SELECT 1 FROM accounts c WHERE c.path <@ a.path AND c.path <> a.path AND "
            f"{_CATEGORY_ONLY.replace('a.type', 'c.type')}) AS has_children "
            f"FROM accounts a WHERE a.path::text = ANY(:paths) AND {_CATEGORY_ONLY}"
        ),
        {"paths": list(paths)},
    ).all()
    return {r.path: {"name": r.name, "has_children": bool(r.has_children)} for r in rows}


SPENDING_BASELINES = ("avg_3mo", "avg_12mo", "same_month_last_year")
_BASELINE_ROW_CAP = 8  # bar rows; totals stay exact (guardrail 6)


def _month_bounds(period: str) -> tuple[date_type, date_type]:
    year, month = int(period[:4]), int(period[5:7])
    start = date_type(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    return start, date_type(year, month, last_day)


def _shift_month(anchor: date_type, months_back: int) -> date_type:
    total = anchor.year * 12 + (anchor.month - 1) - months_back
    return date_type(total // 12, total % 12 + 1, 1)


def spending_baseline(
    session: Session,
    *,
    period: str,
    baseline: str,
    category_subtree: str | None = None,
    group_by: str = "category",
    limit: int = _BASELINE_ROW_CAP,
    today: date_type | None = None,
    account_filters: PostingAccountFilters = PostingAccountFilters(),
) -> dict[str, Any]:
    """Spending for one month against the user's own baseline (issue #76).

    baseline = avg_3mo | avg_12mo | same_month_last_year. When `period` is
    the current month, the baseline is pace-adjusted: baseline months only
    count postings on days <= today's day-of-month (compare like days
    elapsed), so mid-month comparisons aren't misleading.

    group_by=category rolls categories up (top-level by default; one level
    below `category_subtree` when given) and attaches top_payee_mover per
    row. group_by=payee is the drill — same signature, payee rows.
    """
    if baseline not in SPENDING_BASELINES:
        raise LedgerError(f"baseline must be one of {' | '.join(SPENDING_BASELINES)}")
    if group_by not in ("category", "payee"):
        raise LedgerError("group_by must be category | payee in baseline mode")
    try:
        period_start, period_end = _month_bounds(period)
    except (ValueError, IndexError) as exc:
        raise LedgerError(f"period must look like YYYY-MM, got {period!r}") from exc
    if category_subtree is not None:
        check_path(category_subtree)  # before the nlevel() cast below

    today = today or clock.ledger_today()
    like_days = today.day if (period_start <= today <= period_end) else None

    if baseline == "same_month_last_year":
        months = [date_type(period_start.year - 1, period_start.month, 1)]
    else:
        span = 3 if baseline == "avg_3mo" else 12
        months = [_shift_month(period_start, back) for back in range(1, span + 1)]
    k = len(months)
    baseline_start = min(months)
    baseline_end = _month_bounds(f"{max(months).year:04d}-{max(months).month:02d}")[1]

    # Payee: regroup on the payee_id skeleton; labels decrypted app-side (#137).
    key_expr = "t.payee_id" if group_by == "payee" else _child_key_expr(session, category_subtree)

    from_where, params = category_legs(
        subtree=category_subtree,
        expense_only=category_subtree is None,
        account_filters=account_filters,
    )

    def window_conditions(*, is_baseline: bool) -> tuple[str, dict[str, Any]]:
        if is_baseline:
            # Baseline spans whole calendar months; for avg windows the months
            # are contiguous, so the [start, end] range covers exactly them.
            extra = "AND t.date >= :bstart AND t.date <= :bend"
            window_params: dict[str, Any] = {"bstart": baseline_start, "bend": baseline_end}
            if like_days is not None:
                extra += " AND EXTRACT(DAY FROM t.date) <= :like_days"
                window_params["like_days"] = like_days
            return extra, window_params
        return "AND t.date >= :pstart AND t.date <= :pend", {
            "pstart": period_start,
            "pend": period_end,
        }

    def grouped(*, is_baseline: bool) -> dict[str, tuple[Decimal, int]]:
        extra, window_params = window_conditions(is_baseline=is_baseline)
        rows = session.execute(
            text(
                f"SELECT {key_expr} AS key, SUM(p.amount) AS total, "
                f"COUNT(DISTINCT t.id) AS tx_count {from_where} {extra} GROUP BY 1"
            ),
            {**params, **window_params},
        ).all()
        return {r.key: (Decimal(r.total), r.tx_count) for r in rows}

    current = grouped(is_baseline=False)
    base = grouped(is_baseline=True)

    def cents(value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"))

    grand_total = cents(sum((v for v, _ in current.values()), Decimal(0)))
    baseline_total = cents(sum((v for v, _ in base.values()), Decimal(0)) / k)

    keys = set(current) | set(base)
    rows_out: list[dict[str, Any]] = []
    for key in keys:
        amount = cents(current.get(key, (Decimal(0), 0))[0])
        base_avg = cents(base.get(key, (Decimal(0), 0))[0] / k)
        rows_out.append(
            {
                "key": key,
                "amount": str(amount),
                "baseline": str(base_avg),
                "delta": str(cents(amount - base_avg)),
            }
        )
    rows_out.sort(key=lambda r: Decimal(r["amount"]), reverse=True)
    truncated = len(rows_out) > limit
    rows_out = rows_out[:limit]

    if group_by == "category" and rows_out:
        movers = _top_payee_movers(
            session,
            key_expr=key_expr,
            from_where=from_where,
            base_params=params,
            window_conditions=window_conditions,
            keys=[r["key"] for r in rows_out],
            k=k,
        )
        for row in rows_out:
            row["top_payee_mover"] = movers.get(row["key"])

    if group_by == "payee":
        # Keys are payee_id skeletons until here (ordering is numeric); decrypt
        # the surviving top-`limit` labels only (#137). NULL → '(none)'.
        labels = _payee_labels(session, [r["key"] for r in rows_out])
        for row in rows_out:
            row["key"] = labels.get(row["key"], "(none)")

    return {
        "group_by": group_by,
        "period": period,
        "baseline": baseline,
        "grand_total": str(grand_total),
        "baseline_total": str(baseline_total),
        "rows": rows_out,
        "truncated": truncated,
    }


def _top_payee_movers(
    session: Session,
    *,
    key_expr: str,
    from_where: str,
    base_params: dict[str, Any],
    window_conditions: Any,
    keys: list[str],
    k: int,
) -> dict[str, dict[str, Any] | None]:
    """Per returned category row, the payee that moved it most vs baseline —
    one grouped query per window (never per row). Regroups on the payee_id
    skeleton and decrypts the winning labels app-side (#137)."""
    payee_expr = "t.payee_id"

    def grouped(*, is_baseline: bool) -> dict[tuple[str, uuid.UUID | None], tuple[Decimal, int]]:
        extra, window_params = window_conditions(is_baseline=is_baseline)
        rows = session.execute(
            text(
                f"SELECT {key_expr} AS key, {payee_expr} AS payee, SUM(p.amount) AS total, "
                f"COUNT(DISTINCT t.id) AS tx_count {from_where} {extra} "
                f"AND {key_expr} = ANY(:keys) GROUP BY 1, 2"
            ),
            {**base_params, **window_params, "keys": keys},
        ).all()
        return {(r.key, r.payee): (Decimal(r.total), r.tx_count) for r in rows}

    current = grouped(is_baseline=False)
    base = grouped(is_baseline=True)
    out: dict[str, dict[str, Any] | None] = {}
    for key in keys:
        best: dict[str, Any] | None = None
        best_size = Decimal(0)
        payees = {p for (key_, p) in current if key_ == key} | {
            p for (key_, p) in base if key_ == key
        }
        for payee in payees:  # payee is a payee_id (UUID) or None
            cur_total, cur_count = current.get((key, payee), (Decimal(0), 0))
            base_total, base_count = base.get((key, payee), (Decimal(0), 0))
            delta = (cur_total - base_total / k).quantize(Decimal("0.01"))
            if abs(delta) > best_size:
                best_size = abs(delta)
                best = {
                    "payee": payee,  # decrypted to a label below
                    "delta": str(delta),
                    "count": cur_count,
                    "baseline_count": round(base_count / k),
                }
        out[key] = best
    labels = _payee_labels(session, [b["payee"] for b in out.values() if b is not None])
    for best in out.values():
        if best is not None:
            best["payee"] = labels.get(best["payee"], "(none)")
    return out
