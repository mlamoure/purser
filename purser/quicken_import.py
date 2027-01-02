"""Quicken for Mac data-file import (issue #810, decision 168).

``core.quicken_mac`` reads the data file; this service runs it through the
manual-import planner (``purser.qif_import``) that QIF and CSV share, so every
rule of DESIGN §7.2 applies unchanged: mapping-first preview then commit,
per-account cutoffs, sign inversion, split rows, transfer pairing, content-hash
idempotency, the cleared flag, the starting-balance reseat. Row for row, the
content hashes are the ones the CSV export of the same Quicken file produces
(the only text export Quicken for Mac has), and a QIF form of it too.

What it adds is what the data file knows and a QIF export does not:

- per file account: the Quicken type and the Purser type suggested for it,
  whether and when it was closed, its first and last date, and a path to
  create it at;
- per file category: how many lines use it, their total, its Quicken kind and
  the category path each sign of it resolves to under the request;
- ``account_map`` entries that **create** the Purser account, so a whole
  file, closed accounts included, imports in one request;
- a **reconciliation report**: the file's running balance at each year end
  and at the last imported row, and after the commit the ledger's balance on
  the same dates with the difference. A difference is reported, never hidden,
  and nothing is posted to remove it;
- ``close_closed``: after its rows are in, each account the file marks closed
  is closed on the file's closing date, when nothing is left on it;
- ``uncleared_older_than``: what to do with rows the file marks uncleared
  and dates long ago (post them or leave them out; by default they land
  expected like any uncleared row), for the whole request and per account
  (``account_options[...].uncleared``), before a date, a number of days ago or
  the account's cutoff (#850);
- ``cutoff_check``: per account with a feed, the file's and the ledger's
  balance on the day before the first feed row, and what each candidate
  cutoff leaves out (#853);
- ``existing_account``: the Purser account a file account's suggested path or
  name already finds, which ``--write-request`` maps to (#852) unless one
  of the two is closed and the other open (``review``, #895); a ``create``
  entry whose account an earlier run of the same file account created finds
  it, so the same request runs twice (#859);
- ``warnings``: what the reader met that a person should know before
  trusting the import (rows it could not read, dates at an unusual time of
  day, account types it does not know, a file that may lack recent changes).

Preview is read-only and equals the commit for the same request.
"""

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import clock, import_mapping, qif_import, starting_balance, transfers
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser.core import import_overrides as core_overrides
from purser.core import ledger as core
from purser.core import qif as core_qif
from purser.core import quicken_mac
from purser.db import id_in, text_in
from purser.import_mapping import (
    FileAccount,
    OldUncleared,
    Target,
    Targets,
    check_new_paths,
    settle_found,
    split_targets,
    suggested_path,
    uncleared_rules,
)
from purser.ledger import LedgerError
from purser.models import Account, ApiToken, Posting, Transaction
from purser.qif_import import QifAccountOptions, UnclearedRule, UnclearedRules

FORMAT = "quicken"

ZERO = Decimal(0)


def _rules(
    source: quicken_mac.QuickenFile,
    options: dict[str, QifAccountOptions],
    old_uncleared: OldUncleared | None,
    by_account: dict[str, OldUncleared] | None,
) -> UnclearedRules | None:
    """The request's uncleared rules, resolved per file account (shared with
    QIF and CSV, decision 204)."""
    return uncleared_rules(
        [account.name for account in source.accounts], options, old_uncleared, by_account
    )


# What the reader met that the person should know before trusting the import,
# as (stat or note, message). ``{n}`` is the count.
_WARNINGS: tuple[tuple[str, str], ...] = (
    (
        "unreadable_rows",
        "{n} row(s) have no usable date, amount or account and are not imported. The accounts "
        "they belong to cannot be told, so check the reconciliation report for a difference.",
    ),
    (
        "deleted_rows",
        "{n} row(s) Quicken keeps as deleted are not imported. They are not part of any "
        "register balance in Quicken.",
    ),
    (
        "off_noon_dates",
        "{n} row(s) carry a time of day other than 12:00 UTC, where Quicken stores a date. "
        "Their date is read as the UTC calendar day and may be one day off the register's.",
    ),
    (
        "amount_mismatches",
        "{n} row(s) have lines that do not add up to the row's amount. The row's amount is "
        "kept; what the lines leave unexplained goes to the uncategorized category.",
    ),
    (
        "unknown_account_types",
        "{n} account(s) have a Quicken type Purser does not know. No type is suggested: map "
        "each to an existing account, give a type when creating it, or leave it out.",
    ),
    (
        "duplicate_account_names",
        "{n} account(s) share a name with an earlier account and are shown with a number "
        "appended. Rows imported earlier from a text export under the shared name do not "
        "dedup against the numbered account.",
    ),
    (
        "unlinked_transfers",
        "{n} line(s) name another account or line that holds no matching row. Each is "
        "imported as an ordinary row in its own register, as Quicken's balances count it.",
    ),
    (
        "tags_not_found",
        "Tags were not found: Purser cannot tell from this file which transactions its tags "
        "are on. Everything else is imported, without tags.",
    ),
    (
        "wal_standalone",
        "The file is a write-ahead-log database that arrived without its 'data-wal' file. "
        "If Quicken was open or did not quit cleanly, its most recent changes are missing: "
        "quit Quicken, copy the whole .quicken item, and use the copy.",
    ),
    (
        "wal_copied",
        "The file had unsaved changes beside it ('data-wal'). They were read from a private "
        "copy. If Quicken is running, quit it and run this again to be sure nothing is missed.",
    ),
)


def file_warnings(source: quicken_mac.QuickenFile) -> list[dict[str, Any]]:
    """The reader's findings worth a person's attention, for the preview and
    the result: ``{code, count, message}``. An import goes ahead with them;
    they say where to look."""
    out: list[dict[str, Any]] = []
    for code, message in _WARNINGS:
        count = 1 if code in source.notes else source.stats.get(code, 0)
        if count:
            out.append({"code": code, "count": count, "message": message.format(n=count)})
    return out


def _money(value: Decimal) -> str:
    return str(core.quantize(value))


def _split_mapping(source: quicken_mac.QuickenFile, account_map: dict[str, Target]) -> Targets:
    qif_import.check_request_accounts(account_map)
    qif_import.check_file_accounts(len(source.accounts))
    for name in account_map:
        if source.account(name) is None:
            raise LedgerError(f"the file has no account named {name!r}")
    return split_targets(account_map, _file_accounts(source))


def _file_accounts(source: quicken_mac.QuickenFile) -> dict[str, FileAccount]:
    return {
        account.name: FileAccount(
            name=account.name,
            suggested_type=account.suggested_type,
            file_type=account.quicken_type,
            currency=account.currency,
            closed=account.closed,
        )
        for account in source.accounts
    }


# ---------------------------------------------------------------------------
# What the file knows
# ---------------------------------------------------------------------------


def _history(rows: list[core_qif.QifTransaction]) -> list[core_qif.QifTransaction]:
    """A file account's register history: no reminders, no investment rows."""
    return [t for t in rows if not t.scheduled and not t.investment]


# ---------------------------------------------------------------------------
# Reconciliation report
# ---------------------------------------------------------------------------


# The report's year ends, all accounts together: what a file can make the
# report build is bounded before it is built. Shared out evenly, each account
# keeping its latest year ends, and never fewer than the floor. A real file
# (hundreds of accounts, decades each) stays well inside it; the reader's
# date range already bounds one account's span.
_MAX_YEAR_ENDS = 20_000
_MIN_YEAR_ENDS = 10


@dataclass
class _Point:
    as_of: date_type
    # "year_end" | "last_row" | "day_before_cutoff" | "day_before_feed"
    kind: str
    file_balance: Decimal
    transfer_timing: Decimal


def _file_points(
    rows: list[core_qif.QifTransaction],
    opts: QifAccountOptions,
    early: list[tuple[date_type, date_type, Decimal]],
    feed_start: date_type | None = None,
    *,
    max_year_ends: int | None = None,
) -> list[_Point]:
    """The file's running balance at each year end up to the last row the
    request imports, at that row, on the day before the account's cutoff
    (the last day the ledger holds the file's rows and nothing the feed
    owns, #858) and, for an account with a starting balance from the bank,
    on the day before ``feed_start``, its horizon. Amounts are the ones the
    import books (``invert`` applied); every history row counts, cleared or
    not, as it does in Quicken's register, and on the day before the feed
    the rows at or after the cutoff count too: the bank's balance holds them.

    ``early`` lists ``(ledger date, own date, amount)`` for rows the ledger
    holds on another date than the register's: a transfer booked on its
    other side's earlier date, or a row the auto-link pass merged or absorbed
    onto another row's date. Between the two dates the ledger holds the
    amount and the register does not (or the other way round when the
    ledger's date is the later one): that is ``transfer_timing``.

    ``max_year_ends`` keeps only the latest year ends (the balances still
    count every earlier row)."""
    history = sorted(_history(rows), key=lambda t: t.date)
    imported = [t.date for t in history if opts.cutoff is None or t.date < opts.cutoff]
    if not imported:
        return []
    # A transfer booked on its other side's earlier date can precede the
    # register's own first row.
    first = min([history[0].date, *(booked for booked, _, _ in early)])
    last = max(imported)
    marks = [(date_type(year, 12, 31), "year_end") for year in range(first.year, last.year)]
    if marks and marks[-1][0] == last:
        marks.pop()
    if max_year_ends is not None and len(marks) > max_year_ends:
        marks = marks[len(marks) - max_year_ends :]
    marks.append((last, "last_row"))
    if opts.cutoff is not None:
        marks.append((opts.cutoff - timedelta(days=1), "day_before_cutoff"))
    if feed_start is not None and feed_start > first:
        marks.append((feed_start - timedelta(days=1), "day_before_feed"))
    marks.sort(key=lambda mark: mark[0])  # stable: equal dates keep their order
    points: list[_Point] = []
    balance = ZERO
    index = 0
    for as_of, kind in marks:
        while index < len(history) and history[index].date <= as_of:
            amount = history[index].amount
            balance += -amount if opts.invert else amount
            index += 1
        timing = sum(
            (amount for booked, own, amount in early if booked <= as_of < own),
            ZERO,
        ) - sum((amount for booked, own, amount in early if own <= as_of < booked), ZERO)
        points.append(_Point(as_of=as_of, kind=kind, file_balance=balance, transfer_timing=timing))
    return points


def _left_out(
    name: str, rows: list[core_qif.QifTransaction], opts: QifAccountOptions
) -> dict[str, Any]:
    """What the import does not book from a register, by reason, with the
    money each reason holds: zero-amount rows (the ledger takes none),
    reminders (never history) and rows at or after the account's cutoff (the
    feed owns them). Reminders are not part of ``file_balance`` and the cutoff
    rows are dated after its last date, so none of these is a difference."""

    def block(selected: list[core_qif.QifTransaction]) -> dict[str, Any]:
        total = sum((-t.amount if opts.invert else t.amount for t in selected), ZERO)
        return {"rows": len(selected), "total": _money(total)}

    history = _history(rows)
    return {
        "zero_amount": block(
            [t for t in history if t.amount == 0 and not qif_import.moves_money_at_zero(t, name)]
        ),
        "reminders": block([t for t in rows if t.scheduled and not t.investment]),
        "cutoff": block(
            [
                t
                for t in history
                if t.amount != 0 and opts.cutoff is not None and t.date >= opts.cutoff
            ]
        ),
    }


def _ledger_by_day(
    session: Session, account_id: Any
) -> tuple[list[tuple[date_type, Decimal]], list[tuple[date_type, Decimal]]]:
    """An account's posting totals per day: (pending + posted, expected).
    Chain heads only, as the ledger's balances count them: a correction that
    moved a row's date (a starting balance giving way to older history) would
    otherwise count the original on its old date and the reversal on the new
    one (#858)."""
    stmt = (
        select(Transaction.date, Transaction.status, func.sum(Posting.amount))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted", "expected"]),
            bank_lineage.chain_head_clause(),
        )
        .group_by(Transaction.date, Transaction.status)
        .order_by(Transaction.date)
    )
    live: list[tuple[date_type, Decimal]] = []
    expected: list[tuple[date_type, Decimal]] = []
    for when, status, total in session.execute(stmt):
        (expected if status == "expected" else live).append((when, Decimal(total)))
    return live, expected


def _upto(series: list[tuple[date_type, Decimal]], as_of: date_type) -> Decimal:
    return sum((amount for when, amount in series if when <= as_of), ZERO)


def _starting_balance_rows() -> Any:
    """Transactions with a leg on ``equity.opening_balances`` that are not an
    import's: an account's starting balance from the bank (decision 123) and
    its correction chain. An opening balance a file import booked there
    (#860) is one of the file's rows, compared like any other."""
    opening = aliased(Account)
    leg = aliased(Posting)
    row = aliased(Transaction)
    return (
        select(leg.transaction_id)
        .join(opening, opening.id == leg.account_id)
        .join(row, row.id == leg.transaction_id)
        .where(
            opening.path == ledger_service.OPENING_PATH,
            row.origin != core.Origin.IMPORT.value,
        )
    )


def _starting_balance_by_day(session: Session, account_id: Any) -> list[tuple[date_type, Decimal]]:
    """The account's starting balance from the bank on its date: the head of
    its correction chain, as the ledger's balances count it."""
    stmt = (
        select(Transaction.date, func.sum(Posting.amount))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted"]),
            Transaction.id.in_(_starting_balance_rows()),
            bank_lineage.chain_head_clause(),
        )
        .group_by(Transaction.date)
    )
    return [(when, Decimal(total)) for when, total in session.execute(stmt)]


def _linked_moves(
    session: Session,
    one_sided: dict[str, list[tuple[str, date_type, Decimal]]],
    accounts: dict[str, Account | None],
) -> dict[str, list[tuple[date_type, date_type, Decimal]]]:
    """Per file account, ``(ledger date, own date, amount)`` for each
    one-sided row of the request that the auto-link pass merged or absorbed
    into a transfer dated otherwise (#858): the transfer carries the row's
    money on its own date, the earlier of the two sides for a merge. Read at
    the row that carries the bank line now (through corrections). A row
    absorbed into a transfer of its own file import is not moved but lost
    (the pass no longer does that, #848; a ledger from before may hold one):
    it stays unexplained."""
    wanted = {
        content_hash: name
        for name, rows in one_sided.items()
        if accounts.get(name) is not None
        for content_hash, _, _ in rows
    }
    if not wanted:
        return {}
    by_hash: dict[str, Any] = {}
    hash_list = list(wanted)
    for start in range(0, len(hash_list), 500):
        for tx_id, content_hash in session.execute(
            select(Transaction.id, Transaction.content_hash).where(
                Transaction.content_hash.in_(hash_list[start : start + 500])
            )
        ).all():
            if content_hash is not None:
                by_hash[content_hash] = tx_id
    current = bank_lineage.current_rows(session, set(by_hash.values()))
    heads = {
        tx.id: tx
        for tx in session.execute(
            select(Transaction).where(
                id_in(Transaction.id, set(current.values())),
                Transaction.status == "void",
                Transaction.superseded_by.is_not(None),
            )
        ).scalars()
    }
    same_import = transfers.SameFileImport(session)
    moves: dict[str, list[tuple[date_type, date_type, Decimal]]] = {}
    for name, rows in one_sided.items():
        account = accounts.get(name)
        if account is None:
            continue
        for content_hash, own, amount in rows:
            row_id = by_hash.get(content_hash)
            head = heads.get(current[row_id]) if row_id in current else None
            if head is None:
                continue
            into = session.execute(
                select(Transaction)
                .options(selectinload(Transaction.postings))
                .where(Transaction.id == head.superseded_by)
            ).scalar_one_or_none()
            if (
                into is None
                or into.status not in ("pending", "posted", "expected")
                or into.date == own
                or not any(p.account_id == account.id for p in into.postings)
                or same_import(head, into)
            ):
                continue
            moves.setdefault(name, []).append((into.date, own, amount))
    return moves


def _reconciliation(
    session: Session,
    parsed: core_qif.QifFile,
    source: quicken_mac.QuickenFile,
    options: dict[str, QifAccountOptions],
    accounts: dict[str, Account | None],
    *,
    skip: frozenset[str],
    with_ledger: bool,
    uncleared_rule: UnclearedRule | UnclearedRules | None = None,
    effects: qif_import.PlanEffects | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
) -> list[dict[str, Any]]:
    """One entry per mapped file account that holds register history.

    ``accounts`` maps each to its Purser account, or None for one a preview
    would create. Investment accounts are left out: their activity is not
    imported, so there is nothing to compare.

    Per date: ``file_balance``; ``ledger_balance`` (pending + posted) and
    ``difference`` = ledger - file; ``uncleared``, the ledger's expected rows
    up to that date (rows the file marks uncleared import as expected and wait
    outside the balance); ``transfer_timing``, the transfers booked by that
    date whose row in this register is dated later (a transfer whose sides
    carry different dates is booked once, on the earlier);
    ``skipped_uncleared``, the old uncleared rows the request's rule leaves
    out up to that date; and ``unexplained`` = difference + uncleared -
    transfer_timing + skipped_uncleared - starting_balance. ``status`` is
    ``matches`` (no difference), ``explained`` or ``differs``. ``left_out``
    counts the register's rows the import does not book, by reason.

    ``starting_balance`` is the account's starting balance from the bank
    (decision 123) dated on or before the date: the system entry that stands
    for everything before the rows Purser holds, which a feed account's
    rows reseat to the day before the first imported row. It is named, not
    unexplained; whether it agrees with the file is what the
    ``day_before_feed`` date shows. There, on the day before the account's
    first feed row, the ledger is the bank's balance by construction, so the
    file's balance (rows at or after the cutoff included) is compared with
    it without taking the entry out: a difference there is one between
    Quicken and the bank. ``day_before_cutoff`` is the last day on which the
    ledger holds the file's rows and nothing the feed owns (#858).

    The timing and the left-out rows come from classifying the request
    against the ledger as it is (``qif_import.plan_effects``): a leg that
    lands, or already sits, as a one-leg row on its own date has no timing;
    a row the auto-link pass merged onto another row's date has
    (``_linked_moves``).
    """
    if effects is None:
        effects = _effects(
            session,
            parsed,
            options,
            accounts,
            skip,
            uncleared_rule,
            category_overrides=category_overrides,
        )
    linked = _linked_moves(session, effects.one_sided, accounts)
    early = {
        name: [*effects.booked_early.get(name, []), *linked.get(name, [])]
        for name in {*effects.booked_early, *linked}
    }
    reported = sum(
        1
        for a in source.accounts
        if a.name in parsed.transactions and a.name in accounts and not a.investment
    )
    year_ends = max(_MIN_YEAR_ENDS, _MAX_YEAR_ENDS // max(1, reported))
    out: list[dict[str, Any]] = []
    for file_account in source.accounts:
        name = file_account.name
        rows = parsed.transactions.get(name)
        if rows is None or name not in accounts or file_account.investment:
            continue
        opts = qif_import._options_for(options, name)
        left = effects.left_uncleared.get(name, [])
        account = accounts[name]
        start = starting_balance.get(session, account.id) if account is not None else None
        points = _file_points(
            rows,
            opts,
            early.get(name, []),
            start.horizon if start is not None else None,
            max_year_ends=year_ends,
        )
        live: list[tuple[date_type, Decimal]] = []
        expected: list[tuple[date_type, Decimal]] = []
        plug: list[tuple[date_type, Decimal]] = []
        compare = with_ledger and account is not None
        if compare:
            assert account is not None
            live, expected = _ledger_by_day(session, account.id)
            plug = _starting_balance_by_day(session, account.id)
        balances: list[dict[str, Any]] = []
        status: str | None = "matches" if compare else None
        for point in points:
            entry: dict[str, Any] = {
                "as_of": point.as_of.isoformat(),
                "kind": point.kind,
                "file_balance": _money(point.file_balance),
                "transfer_timing": _money(point.transfer_timing),
                "skipped_uncleared": _money(_upto(left, point.as_of)),
                "ledger_balance": None,
                "uncleared": None,
                "starting_balance": None,
                "difference": None,
                "unexplained": None,
            }
            if compare:
                ledger_balance = _upto(live, point.as_of)
                uncleared = _upto(expected, point.as_of)
                # On the day before the feed the entry is what makes the
                # ledger the bank's: compared, not taken out.
                entry_amount = ZERO if point.kind == "day_before_feed" else _upto(plug, point.as_of)
                difference = ledger_balance - point.file_balance
                unexplained = (
                    difference
                    + uncleared
                    - point.transfer_timing
                    + _upto(left, point.as_of)
                    - entry_amount
                )
                entry.update(
                    ledger_balance=_money(ledger_balance),
                    uncleared=_money(uncleared),
                    starting_balance=_money(entry_amount),
                    difference=_money(difference),
                    unexplained=_money(unexplained),
                )
                if unexplained != 0:
                    status = "differs"
                elif difference != 0 and status == "matches":
                    status = "explained"
            balances.append(entry)
        out.append(
            {
                "file_account": name,
                "account": (
                    {"id": str(account.id), "path": account.path} if account is not None else None
                ),
                "status": status,
                "balances": balances,
                "left_out": {
                    **_left_out(name, rows, opts),
                    "old_uncleared": {
                        "rows": len(left),
                        "total": _money(sum((amount for _, amount in left), ZERO)),
                    },
                },
            }
        )
    return out


def _effects(
    session: Session,
    parsed: core_qif.QifFile,
    options: dict[str, QifAccountOptions],
    accounts: dict[str, Account | None],
    skip: frozenset[str],
    uncleared_rule: UnclearedRule | UnclearedRules | None,
    *,
    category_overrides: Sequence[core_overrides.Override] | None = None,
) -> qif_import.PlanEffects:
    return qif_import.plan_effects(
        session,
        parsed,
        options,
        mapped=frozenset(accounts),
        skip=skip,
        fmt=FORMAT,
        uncleared_rule=uncleared_rule,
        account_ids={name: None if acct is None else acct.id for name, acct in accounts.items()},
        category_overrides=category_overrides,
    )


def first_held_row(session: Session, account_id: Any) -> date_type | None:
    """The date of the first row Purser holds on an account from any source
    but a file import (#896): a feed row (any status), or a pending or
    posted row entered by hand, by an agent or a rule. A file import's rows
    (origin ``import`` without a source fetch: this import's, either half,
    or an earlier one's) and the starting balance from the bank, which gives
    way to older history, are not counted. The suggested cutoff of an
    account with a feed, in both halves of a Quicken import: a cutoff on it
    leaves no row Purser held before it, so the file's rows stop where
    Purser's own begin."""
    first: date_type | None = session.execute(
        select(func.min(Transaction.date))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account_id,
            (Transaction.source_fetch_id.is_not(None))
            | (
                Transaction.status.in_(["pending", "posted"])
                & (Transaction.origin != core.Origin.IMPORT.value)
                & Transaction.id.not_in(_starting_balance_rows())
            ),
        )
    ).scalar_one_or_none()
    return first


@dataclass(frozen=True)
class PlannedRow:
    """One posting a commit of a request would add on the Purser account of a
    file account: dated as booked, its amount there, its status (``posted``,
    ``pending`` or ``expected``). ``promoted`` marks an ``expected`` row the
    ledger holds that the commit posts; ``absorbed`` a one-leg row it holds
    that a completed transfer takes the place of (its amount is then minus
    the row's)."""

    on: date_type
    amount: Decimal
    status: str
    promoted: bool = False
    absorbed: bool = False


def planned_rows(
    session: Session,
    source: quicken_mac.QuickenFile,
    *,
    names: Collection[str],
    account_map: dict[str, Target],
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, QifAccountOptions] | None = None,
    old_uncleared: OldUncleared | None = None,
    uncleared_by_account: dict[str, OldUncleared] | None = None,
    **_ignored: Any,
) -> dict[str, list[PlannedRow]]:
    """What a commit of this request would add, posting by posting, on the
    accounts of the file accounts ``names``: the investment half of the same
    request asks for its accounts before the register half has written, so
    its preview counts what the register half brings in the same commit
    (#889, #901). Read-only; the same plan the commit executes
    (``qif_import._classify`` over the same collection), so it is exact for
    every row the plan writes. What the auto-link pass does afterwards is
    not in it, as it is in no preview."""
    wanted = set(names)
    out: dict[str, list[PlannedRow]] = {name: [] for name in wanted}
    if not wanted:
        return out
    options = account_options or {}
    rule = _rules(source, options, old_uncleared, uncleared_by_account)
    mapping = _split_mapping(source, account_map)
    settle_found(mapping, check_new_paths(session, mapping.new, FORMAT))
    parsed = quicken_mac.to_qif_file(source)
    skip = mapping.skip | qif_import._unmapped_investment(
        parsed, {**mapping.existing, **dict.fromkeys(mapping.new, "")}
    )
    accounts = {
        name: ledger_service.resolve_account(session, ref) for name, ref in mapping.existing.items()
    }
    collected = qif_import._collect(
        parsed,
        options,
        skip=skip,
        fallback=qif_import._FALLBACK_DESCRIPTION[FORMAT],
        matcher=qif_import._override_matcher(session, category_overrides),
    )
    existing = qif_import._existing_hashes(session, collected.all_hashes)
    _counts, actions = qif_import._classify(
        collected,
        existing,
        qif_import._promotable_hashes(session, existing),
        rule,
        qif_import._stored_one_legs(
            session, collected, existing, {name: a.id for name, a in accounts.items()}
        ),
    )

    def transfer(action: Any, status: str) -> None:
        if action.from_name in wanted:
            out[action.from_name].append(PlannedRow(action.date, -action.amount, status))
        if action.to_name in wanted:
            out[action.to_name].append(PlannedRow(action.date, action.amount, status))

    held: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)  # hash -> (name, amount)
    promoted: set[str] = set()
    for action in actions:
        if isinstance(action, qif_import._TransferCreate):
            transfer(action, action.status.value)
        elif isinstance(action, qif_import._Complete):
            transfer(action.transfer, core.Status.POSTED.value)
            for name, content_hash, amount in action.one_legs:
                if name in wanted:
                    held[content_hash].append((name, amount))
        elif isinstance(action, qif_import._OpeningCreate):
            if action.qif_name in wanted:
                out[action.qif_name].append(
                    PlannedRow(action.date, action.amount, core.Status.POSTED.value)
                )
        elif isinstance(action, qif_import._FlatCreate | qif_import._SplitCreate):
            if action.qif_name in wanted:
                out[action.qif_name].append(
                    PlannedRow(action.date, action.amount, action.status.value)
                )
        elif isinstance(action, qif_import._Promote):
            promoted.add(action.content_hash)
    # Rows the ledger holds that the plan posts or absorbs: their date and
    # their amount on each wanted account, read from the ledger.
    ids = {accounts[name].id: name for name in wanted if name in accounts}
    lookup = set(held) | promoted
    if lookup and ids:
        rows = session.execute(
            select(Transaction.content_hash, Transaction.date, Posting.account_id, Posting.amount)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(text_in(Transaction.content_hash, lookup), id_in(Posting.account_id, ids))
        )
        for row_hash, when, account_id, amount in rows:
            owner = ids[account_id]
            if row_hash in promoted:
                out[owner].append(
                    PlannedRow(when, Decimal(amount), core.Status.POSTED.value, promoted=True)
                )
            elif any(n == owner for n, _a in held.get(row_hash or "", [])):
                out[owner].append(
                    PlannedRow(when, -Decimal(amount), core.Status.POSTED.value, absorbed=True)
                )
    return out


def override_legs(
    session: Session,
    source: quicken_mac.QuickenFile,
    *,
    names: Collection[str],
    account_map: dict[str, Target],
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, QifAccountOptions] | None = None,
    **_ignored: Any,
) -> dict[str, list[tuple[str, date_type, Decimal, int]]]:
    """Per file account of ``names``: the legs this half books on it from
    unlinked lines of other accounts that a category override sends there
    (``[Account]``, #855), as (the sending file account, the day, the
    amount on this account, the override's ``within_days``). Only lines both
    of whose sides fall inside their histories, which this half books as one
    transfer. The investment half pairs its own row of the same amount
    within the window with such a leg instead of booking it again (#894,
    #893). Read-only, from the file and the request alone."""
    wanted = set(names)
    if not wanted or not category_overrides:
        return {}
    mapping = _split_mapping(source, account_map)
    parsed = quicken_mac.to_qif_file(source)
    skip = mapping.skip | qif_import._unmapped_investment(
        parsed, {**mapping.existing, **dict.fromkeys(mapping.new, "")}
    )
    matcher = qif_import._override_matcher(session, category_overrides)
    collected = qif_import._collect(
        parsed,
        account_options or {},
        skip=skip,
        fallback=qif_import._FALLBACK_DESCRIPTION[FORMAT],
        matcher=matcher,
    )
    out: dict[str, list[tuple[str, date_type, Decimal, int]]] = defaultdict(list)
    for group in collected.groups:
        for leg in group.legs:
            if (
                leg.override is not None
                and leg.other_name in wanted
                and leg.qif_name not in wanted
                and leg.self_older
                and leg.other_older
            ):
                window = matcher.overrides[leg.override].window if matcher is not None else 0
                out[leg.other_name].append((leg.qif_name, leg.booked, -leg.amount, window))
    return dict(out)


# ---------------------------------------------------------------------------
# Overlap with what the ledger already holds (#851)
# ---------------------------------------------------------------------------


def _month(day: date_type) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _overlaps(
    session: Session,
    parsed: core_qif.QifFile,
    options: dict[str, QifAccountOptions],
    accounts: dict[str, Account | None],
    effects: qif_import.PlanEffects,
) -> list[dict[str, Any]]:
    """The months in which this request adds rows to an account that already
    holds rows there, and that would then not hold what the file does (#851).

    Per Purser account (the file accounts mapped into it together), per
    month in which the plan adds something: what the ledger holds there now
    (live and expected rows, the starting balance from the bank aside),
    plus what the plan adds, against the file's own total for the month (the
    rows the request imports, a transfer counted on the date the ledger books
    it, rows an uncleared rule leaves out not counted). A month that already
    holds rows and would come out different is listed. The common cause is
    an earlier import of the same history in another shape, which content
    hashes cannot recognise: a CSV export writes a split as one row per
    line, and the file's split row is new to the ledger beside them. Each
    entry's ``cutoff`` is the first row the ledger holds in those months: a
    cutoff there imports only what is older and leaves the months to what is
    held. Read before the commit; the commit's result repeats what its
    preview said."""
    groups: dict[Any, tuple[Account, list[str]]] = {}
    for name, account in accounts.items():
        if account is not None and name in parsed.transactions:
            groups.setdefault(account.id, (account, []))[1].append(name)
    out: list[dict[str, Any]] = []
    for account, names in groups.values():
        added: dict[str, list[Decimal]] = defaultdict(list)
        for name in names:
            for when, amount in effects.created.get(name, []):
                added[_month(when)].append(amount)
        if not added:
            continue
        cutoffs = [qif_import._options_for(options, name).cutoff for name in names]
        through = None if None in cutoffs else max(c for c in cutoffs if c is not None)
        in_file: dict[str, Decimal] = defaultdict(Decimal)
        for name in names:
            opts = qif_import._options_for(options, name)
            for t in _history(parsed.transactions[name]):
                if opts.cutoff is None or t.date < opts.cutoff:
                    in_file[_month(t.date)] += -t.amount if opts.invert else t.amount
            for when, amount in effects.left_uncleared.get(name, []):
                in_file[_month(when)] -= amount
            for booked, own, amount in effects.booked_early.get(name, []):
                in_file[_month(own)] -= amount
                in_file[_month(booked)] += amount
        stmt = (
            select(Transaction.date, Posting.amount)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(["pending", "posted", "expected"]),
                Transaction.id.not_in(_starting_balance_rows()),
                bank_lineage.chain_head_clause(),
            )
        )
        if through is not None:
            stmt = stmt.where(Transaction.date < through)
        held: dict[str, list[Decimal]] = defaultdict(list)
        first_held: dict[str, date_type] = {}
        for when, amount in session.execute(stmt):
            if _month(when) in added:
                held[_month(when)].append(Decimal(amount))
                first_held[_month(when)] = min(when, first_held.get(_month(when), when))
        months: list[dict[str, Any]] = []
        for month in sorted(added):
            if not held.get(month):
                continue
            off = sum(held[month], ZERO) + sum(added[month], ZERO) - in_file[month]
            if off != 0:
                months.append(
                    {
                        "month": month,
                        "rows": len(added[month]),
                        "held_rows": len(held[month]),
                        "difference": _money(off),
                    }
                )
        if months:
            out.append(
                {
                    "file_accounts": names,
                    "account": {"id": str(account.id), "path": account.path},
                    "rows": sum(m["rows"] for m in months),
                    "held_rows": sum(m["held_rows"] for m in months),
                    "months": months,
                    "cutoff": min(first_held[m["month"]] for m in months).isoformat(),
                }
            )
    return out


def _overlap_warnings(overlaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not overlaps:
        return []
    rows = sum(entry["rows"] for entry in overlaps)
    months = sum(len(entry["months"]) for entry in overlaps)
    return [
        {
            "code": "overlapping_import",
            "count": rows,
            "message": (
                f"{rows} row(s) this import adds fall in {months} month(s) of "
                f"{len(overlaps)} account(s) that already hold rows there, and those months "
                "would then not match the file (see 'overlaps'). The ledger probably holds "
                "the same history from an earlier import in another shape: a CSV export "
                "writes a split as one row per line, which does not match the file's split "
                "row. Remove the earlier rows of those months, or set a cutoff, before "
                "importing."
            ),
        }
    ]


def _cutoff_check(
    session: Session,
    account: Account,
    rows: list[core_qif.QifTransaction],
    opts: QifAccountOptions,
) -> dict[str, Any] | None:
    """For an account with a feed (#853): the file's balance on the day
    before the first feed row beside the ledger's on that day, and per
    candidate cutoff (the suggested one, the first row Purser holds on the
    account from any source, #896; the first feed row's date; the old
    suggestion three days before it; the request's own) the file's balance
    before it, the rows between it and the first feed row that no import and
    no feed will deliver (``left_out``) and the rows from the first feed row
    up to it that the import books beside the feed's (``overlap``). When the
    two balances agree and Purser holds nothing before the feed, the first
    feed row's date leaves nothing out."""
    first_feed = qif_import._earliest_feed_date(session, account.id)
    if first_feed is None:
        return None
    suggested = first_held_row(session, account.id) or first_feed
    history = [t for t in _history(rows) if t.amount != 0]

    def amount(t: core_qif.QifTransaction) -> Decimal:
        return -t.amount if opts.invert else t.amount

    def block(selected: list[core_qif.QifTransaction]) -> dict[str, Any]:
        return {"rows": len(selected), "total": _money(sum(map(amount, selected), ZERO))}

    live, _ = _ledger_by_day(session, account.id)
    candidates = [suggested]
    for candidate in (first_feed, first_feed - qif_import.DEFAULT_CUTOFF_MARGIN, opts.cutoff):
        if candidate is not None and candidate not in candidates:
            candidates.append(candidate)
    return {
        "first_feed_date": first_feed.isoformat(),
        "file_balance": _money(sum((amount(t) for t in history if t.date < first_feed), ZERO)),
        "ledger_balance": _money(_upto(live, first_feed - timedelta(days=1))),
        "choices": [
            {
                "cutoff": cutoff.isoformat(),
                "suggested": cutoff == suggested,
                "requested": cutoff == opts.cutoff,
                "file_balance": _money(sum((amount(t) for t in history if t.date < cutoff), ZERO)),
                "left_out": block([t for t in history if cutoff <= t.date < first_feed]),
                "overlap": block([t for t in history if first_feed <= t.date < cutoff]),
            }
            for cutoff in candidates
        ],
    }


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


def preview(
    session: Session,
    source: quicken_mac.QuickenFile,
    *,
    account_map: dict[str, Target] | None = None,
    category_map: dict[str, str | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, QifAccountOptions] | None = None,
    old_uncleared: OldUncleared | None = None,
    uncleared_by_account: dict[str, OldUncleared] | None = None,
    balance_only_categories: Collection[str] | None = None,
) -> dict[str, Any]:
    """Read-only preview of a Quicken for Mac file under a request: the
    shared planner's preview (counts equal to the commit's) plus the file's
    own facts, its warnings, the category resolution and the file side of
    the reconciliation report. Writes nothing."""
    options = account_options or {}
    category_map = category_map or {}
    balance_names = qif_import.check_balance_only(balance_only_categories, category_map)
    rule = _rules(source, options, old_uncleared, uncleared_by_account)
    mapping = _split_mapping(source, account_map or {})
    settle_found(mapping, check_new_paths(session, mapping.new, FORMAT))
    parsed = quicken_mac.to_qif_file(source)

    base = qif_import.preview(
        session,
        "",
        account_map=mapping.existing,
        account_options=options,
        category_overrides=category_overrides,
        fmt=FORMAT,
        skip=mapping.skip,
        parsed=parsed,
        planned=frozenset(mapping.new),
        uncleared_rule=rule,
        balance_only_categories=balance_names,
        category_map=category_map,
    )

    with_rows = {entry["name"]: entry for entry in base["accounts"]}
    existing_accounts = import_mapping.existing_accounts(session, _file_accounts(source).values())
    resolved: dict[str, Account | None] = dict.fromkeys(mapping.new)
    for name, ref in mapping.existing.items():
        resolved[name] = ledger_service.resolve_account(session, ref)
    accounts_out: list[dict[str, Any]] = []
    for file_account in source.accounts:
        name = file_account.name
        entry = with_rows.get(name)
        if entry is None:
            # An account with no rows at all: listed, nothing to import.
            entry = {
                "name": name,
                "type": file_account.suggested_type or quicken_mac.UNKNOWN_TYPE,
                "mapped": None,
                "transactions": 0,
                "default_cutoff": None,
                "counts": qif_import._Counts().as_dict(),
                "sign": {"positive": "0", "negative": "0", "net": "0", "suspect": False},
            }
        history = _history(parsed.transactions.get(name, []))
        new = mapping.new.get(name)
        target = resolved.get(name)
        if entry["default_cutoff"] is not None and target is not None:
            # One suggestion in both halves (#896): the first row Purser holds
            # on the account from any source, never later than the feed's.
            held = first_held_row(session, target.id)
            if held is not None:
                entry = {**entry, "default_cutoff": held.isoformat()}
        accounts_out.append(
            {
                **entry,
                "quicken_type": file_account.quicken_type,
                "suggested_type": file_account.suggested_type,
                "suggested_path": suggested_path(name, file_account.suggested_type),
                "investment": file_account.investment,
                "closed": file_account.closed,
                "closed_on": file_account.closed_on.isoformat() if file_account.closed_on else None,
                "currency": file_account.currency,
                "first_date": min(t.date for t in history).isoformat() if history else None,
                "last_date": max(t.date for t in history).isoformat() if history else None,
                "skipped": name in mapping.skip,
                "will_create": (
                    {"name": new.name, "type": new.type, "path": new.path}
                    if new is not None
                    else None
                ),
                "found_created": mapping.found.get(name),
                "existing_account": existing_accounts.get(name),
                "cutoff_check": (
                    _cutoff_check(
                        session,
                        target,
                        parsed.transactions.get(name, []),
                        qif_import._options_for(options, name),
                    )
                    if target is not None
                    else None
                ),
            }
        )

    import_mapping.settle_closed_matches(accounts_out)
    effects = _effects(
        session,
        parsed,
        options,
        resolved,
        mapping.skip,
        rule,
        category_overrides=category_overrides,
    )
    overlaps = _overlaps(session, parsed, options, resolved, effects)
    return {
        **base,
        "accounts": accounts_out,
        "file": {"model_version": source.model_version, **source.stats},
        "warnings": [*file_warnings(source), *base["warnings"], *_overlap_warnings(overlaps)],
        "overlaps": overlaps,
        "category_details": import_mapping.category_details(
            session, parsed, options, category_map, balance_names
        ),
        "reconciliation": _reconciliation(
            session,
            parsed,
            source,
            options,
            resolved,
            skip=mapping.skip,
            with_ledger=False,
            uncleared_rule=rule,
            effects=effects,
            category_overrides=category_overrides,
        ),
    }


# ---------------------------------------------------------------------------
# Commit
# ---------------------------------------------------------------------------


def _unmapped(parsed: core_qif.QifFile, mapping: Targets) -> list[str]:
    """File accounts with rows the request says nothing about. An investment
    account may be left out (DESIGN §7.2, decision 84); any other must be
    mapped, created or skipped."""
    known = set(mapping.existing) | set(mapping.new) | mapping.skip
    return [
        name
        for name in parsed.transactions
        if name not in known and name not in parsed.investment_accounts
    ]


def commit(
    session: Session,
    source: quicken_mac.QuickenFile,
    *,
    account_map: dict[str, Target],
    category_map: dict[str, str | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, QifAccountOptions] | None = None,
    old_uncleared: OldUncleared | None = None,
    uncleared_by_account: dict[str, OldUncleared] | None = None,
    close_closed: bool = False,
    closed_elsewhere: Collection[str] = (),
    balance_only_categories: Collection[str] | None = None,
    token: ApiToken | None,
) -> dict[str, Any]:
    """Import a Quicken for Mac file. Idempotent: the same request again
    creates nothing, a ``create`` entry included (it finds the account its
    first run created, #859). The caller commits the session.

    ``closed_elsewhere`` names file accounts that ``close_closed`` leaves to a
    later step of the same request: the investment accounts whose half runs
    after this one (#889). That half writes their holdings and cash and then
    closes them itself, so none is closed before all of its rows are in.

    The request's targets and ``balance_only_categories`` are checked first,
    before the overlap read or any write (#984)."""
    category_map = category_map or {}
    qif_import.check_category_map(session, category_map)
    balance_names = qif_import.check_balance_only(balance_only_categories, category_map)
    qif_import._override_matcher(session, category_overrides)
    options = account_options or {}
    rule = _rules(source, options, old_uncleared, uncleared_by_account)
    mapping = _split_mapping(source, account_map)
    parsed = quicken_mac.to_qif_file(source)
    settle_found(mapping, check_new_paths(session, mapping.new, FORMAT))
    for ref in mapping.existing.values():
        ledger_service.resolve_account(session, ref)  # an unknown target: refused by name
    missing = _unmapped(parsed, mapping)
    if missing:
        shown = ", ".join(repr(name) for name in missing[:10])
        more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        raise LedgerError(
            f"no mapping for file account(s) {shown}{more}: map each to an account, "
            "to an account to create, or to null to leave it out"
        )

    # What the ledger already holds in the months this request adds to (#851),
    # read before anything is written, as the preview read it.
    before: dict[str, Account | None] = dict.fromkeys(mapping.new)
    for name, ref in mapping.existing.items():
        before[name] = ledger_service.resolve_account(session, ref)
    overlaps = _overlaps(
        session,
        parsed,
        options,
        before,
        _effects(
            session,
            parsed,
            options,
            before,
            mapping.skip,
            rule,
            category_overrides=category_overrides,
        ),
    )

    result = qif_import.import_qif(
        session,
        content=quicken_mac.dump(source),
        account_map=mapping.existing,
        category_map=category_map,
        category_overrides=category_overrides,
        account_options=options,
        fmt=FORMAT,
        skip=mapping.skip,
        parsed=parsed,
        new_accounts=mapping.new,
        uncleared_rule=rule,
        balance_only_categories=balance_names,
        token=token,
    )
    session.flush()

    resolved: dict[str, Account | None] = {}
    for name, ref in mapping.existing.items():
        resolved[name] = ledger_service.resolve_account(session, ref)
    for name, new in mapping.new.items():
        assert new.path is not None
        resolved[name] = ledger_service.account_by_path(session, new.path)

    closed, left_open = (
        _close_closed(session, source, resolved, token=token, leave=frozenset(closed_elsewhere))
        if close_closed
        else ([], [])
    )
    return {
        **result,
        "accounts_created": result.get("accounts_created", []),
        "accounts_found": sorted(mapping.found.values()),
        "warnings": [
            *file_warnings(source),
            *result["warnings"],
            *_overlap_warnings(overlaps),
        ],
        "overlaps": overlaps,
        "reconciliation": _reconciliation(
            session,
            parsed,
            source,
            options,
            resolved,
            skip=mapping.skip,
            with_ledger=True,
            uncleared_rule=rule,
            category_overrides=category_overrides,
        ),
        "closed": closed,
        "left_open": left_open,
    }


def _close_closed(
    session: Session,
    source: quicken_mac.QuickenFile,
    resolved: dict[str, Account | None],
    *,
    token: ApiToken | None,
    leave: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Close each mapped Purser account whose file account is closed, on the
    file's closing date, when nothing is left on it. An account with a
    balance, with rows still expected, that several file accounts were mapped
    into, or that the close refuses stays open and is reported with the
    reason; nothing is posted to force it shut. The file accounts in
    ``leave`` are another step's to close (#889): neither closed nor listed
    here, though they still count as sharing an account."""
    closed: list[dict[str, Any]] = []
    left_open: list[dict[str, Any]] = []
    today = clock.ledger_today()
    targets: dict[Any, list[str]] = defaultdict(list)
    for name, account in resolved.items():
        if account is not None:
            targets[account.id].append(name)
    for name, account in resolved.items():
        file_account = source.account(name)
        if account is None or file_account is None or not file_account.closed:
            continue
        if name in leave:
            continue
        where = {"file_account": name, "account": account.path}
        if account.closed_at is not None:
            continue  # closed already, by an earlier run or by hand
        live, expected = _ledger_by_day(session, account.id)
        balance = sum((amount for _, amount in live), ZERO)
        sharing = [other for other in targets[account.id] if other != name]
        if sharing:
            # Several file accounts were mapped into this one: closing it for
            # one of them would close it for the others.
            left_open.append(
                {
                    **where,
                    "reason": "shared_account",
                    "balance": _money(balance),
                    "detail": f"also receives {', '.join(repr(other) for other in sharing)}",
                }
            )
            continue
        if balance != 0:
            left_open.append({**where, "reason": "balance", "balance": _money(balance)})
            continue
        if expected:
            left_open.append(
                {
                    **where,
                    "reason": "uncleared_rows",
                    "balance": _money(balance),
                    "detail": f"{len(expected)} day(s) hold rows still expected; "
                    "post or void them, then close the account",
                }
            )
            continue
        # The file's date, but never before the account's last transaction
        # (Quicken does not check) and never in the future.
        last = max((when for when, _ in live), default=None)
        closed_on = file_account.closed_on or last or today
        if last is not None and closed_on < last:
            closed_on = last
        closed_on = min(closed_on, today)
        try:
            with session.begin_nested():
                ledger_service.close_account(
                    session,
                    account_id=account.id,
                    adjustment_category=None,
                    token=token,
                    closed_on=closed_on,
                )
        except LedgerError as exc:
            left_open.append(
                {**where, "reason": "refused", "balance": _money(balance), "detail": str(exc)}
            )
            continue
        closed.append(
            {
                **where,
                "closed_on": closed_on.isoformat(),
                "file_closed_on": (
                    file_account.closed_on.isoformat() if file_account.closed_on else None
                ),
            }
        )
    return closed, left_open
