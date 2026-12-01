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
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import clock, qif_import, starting_balance, transfers
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser.core import import_overrides as core_overrides
from purser.core import ledger as core
from purser.core import qif as core_qif
from purser.core import quicken_mac
from purser.db import id_in, text_in
from purser.ledger import LedgerError, NotFoundError
from purser.models import Account, ApiToken, AuditLog, Posting, Transaction
from purser.qif_import import NewAccount, QifAccountOptions, UnclearedRule, UnclearedRules

FORMAT = "quicken"

# Types whose balance is money owed: a new account for one is suggested
# under ``liabilities``, any other under ``assets``.
_LIABILITY_TYPES = frozenset({"credit_card", "loan"})

ZERO = Decimal(0)


@dataclass(frozen=True)
class CreateAccount:
    """An ``account_map`` entry that creates the Purser account at commit.
    Every field is optional: the name defaults to the file account's, the type
    to the one suggested for its Quicken type, the path to ``suggested_path``."""

    name: str | None = None
    type: str | None = None
    path: str | None = None


# A file account maps to an existing account (id or path), to one the commit
# creates, or to None: do not import it.
Target = str | CreateAccount | None


# ``OldUncleared.before`` for "before the account's own cutoff".
CUTOFF = "cutoff"
# ``OldUncleared.action`` for "no rule here": the account's uncleared rows land
# expected whatever the request-wide rule says.
EXPECTED = "expected"


@dataclass(frozen=True)
class OldUncleared:
    """A rule for rows the file marks uncleared (#810, #850): ``post`` them or
    ``leave_out`` when they are dated before ``before`` (a date, or
    ``"cutoff"``: the account's own cutoff, every row of an account that has
    none) or more than ``days`` before today. ``expected`` is no rule: the
    rows land ``expected`` like every uncleared row (see
    :class:`purser.qif_import.UnclearedRule`), which an account's own entry
    uses to keep the request-wide rule off it. A date makes the request the
    same request whenever it runs; ``days`` moves with the ledger day."""

    days: int | None
    action: str
    before: date_type | str | None = None

    def rule(self, cutoff: date_type | None, where: str) -> UnclearedRule | None:
        if self.action == EXPECTED:
            return None
        if self.action not in qif_import.UNCLEARED_ACTIONS:
            raise LedgerError(
                f"{where}.action is {self.action!r}: choose "
                f"{', '.join(qif_import.UNCLEARED_ACTIONS)} or {EXPECTED}"
            )
        if (self.days is None) == (self.before is None):
            raise LedgerError(f"{where} needs one of days or before")
        if self.days is not None:
            if self.days < 0:
                raise LedgerError(f"{where}.days cannot be negative")
            return UnclearedRule(
                before=clock.ledger_today() - timedelta(days=self.days), action=self.action
            )
        if self.before == CUTOFF:
            return UnclearedRule(before=cutoff or date_type.max, action=self.action)
        if not isinstance(self.before, date_type):
            raise LedgerError(f"{where}.before is a date or {CUTOFF!r}")
        return UnclearedRule(before=self.before, action=self.action)


def _rules(
    source: quicken_mac.QuickenFile,
    options: dict[str, QifAccountOptions],
    old_uncleared: OldUncleared | None,
    by_account: dict[str, OldUncleared] | None,
) -> UnclearedRules | None:
    """The request's uncleared rules, resolved per file account: an account's
    own entry, else the request-wide rule. ``cutoff`` and ``days`` are read
    here, so the planner only ever sees dates."""
    by_account = by_account or {}
    for name in by_account:
        if source.account(name) is None:
            raise LedgerError(
                f"account_options[{name!r}].uncleared: the file has no account named {name!r}"
            )
    if old_uncleared is None and not by_account:
        return None
    resolved: dict[str, UnclearedRule | None] = {}
    for account in source.accounts:
        cutoff = qif_import._options_for(options, account.name).cutoff
        if account.name in by_account:
            resolved[account.name] = by_account[account.name].rule(
                cutoff, f"account_options[{account.name!r}].uncleared"
            )
        elif old_uncleared is not None:
            resolved[account.name] = old_uncleared.rule(cutoff, "uncleared_older_than")
    return UnclearedRules(default=None, by_account=resolved)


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


def suggested_path(name: str, account_type: str | None) -> str | None:
    """Where a new account for a file account would go: its name as a label
    under ``liabilities`` or ``assets``. None when the type is not known or
    the name has nothing a path label can be made from; the caller then
    names a path."""
    if account_type is None:
        return None
    try:
        label = core.path_label(name)
    except ValueError:
        return None
    root = "liabilities" if account_type in _LIABILITY_TYPES else "assets"
    return f"{root}.{label}"


@dataclass
class _Mapping:
    existing: dict[str, str]  # file account -> account ref
    new: dict[str, NewAccount]  # file account -> account to create
    skip: frozenset[str]  # file accounts mapped to None
    # file account -> path of the account a ``create`` entry found, because an
    # earlier run of this import created it (#859)
    found: dict[str, str] = field(default_factory=dict)


def _split_mapping(source: quicken_mac.QuickenFile, account_map: dict[str, Target]) -> _Mapping:
    qif_import.check_request_accounts(account_map)
    qif_import.check_file_accounts(len(source.accounts))
    existing: dict[str, str] = {}
    new: dict[str, NewAccount] = {}
    skip: set[str] = set()
    for name, target in account_map.items():
        file_account = source.account(name)
        if file_account is None:
            raise LedgerError(f"the file has no account named {name!r}")
        if target is None:
            skip.add(name)
        elif isinstance(target, CreateAccount):
            account_type = target.type or file_account.suggested_type
            if account_type is None:
                raise LedgerError(
                    f"cannot create {name!r} without a type: its Quicken type "
                    f"{file_account.quicken_type!r} is not one Purser knows. Give the account "
                    f"to create a type ({', '.join(sorted(ledger_service.REAL_TYPES))}), map it "
                    "to an existing account, or leave it out"
                )
            if account_type not in ledger_service.REAL_TYPES:
                raise LedgerError(
                    f"cannot create {name!r} as {account_type!r}: choose one of "
                    f"{', '.join(sorted(ledger_service.REAL_TYPES))}"
                )
            path = target.path or suggested_path(target.name or name, account_type)
            if path is None:
                raise LedgerError(
                    f"no account path can be made from the name {name!r}; "
                    "give the account to create a path"
                )
            new[name] = NewAccount(
                name=target.name or name,
                type=account_type,
                path=path,
                currency=file_account.currency,
            )
        else:
            existing[name] = target
    return _Mapping(existing=existing, new=new, skip=frozenset(skip))


def _created_earlier(session: Session) -> dict[str, set[str] | None]:
    """The accounts earlier Quicken imports created: path -> the file
    accounts each was created for (None when the run predates that record,
    which then kept the paths only). Read from the imports' audit rows."""
    out: dict[str, set[str] | None] = {}
    rows = session.execute(
        select(AuditLog.before_after).where(
            AuditLog.action == f"{FORMAT}.import", AuditLog.kind == "change"
        )
    ).scalars()
    for before_after in rows:
        after = (before_after or {}).get("after") or {}
        created_for = after.get("accounts_created_for")
        if isinstance(created_for, dict):
            for name, path in created_for.items():
                known = out.setdefault(str(path), set())
                if known is not None:
                    known.add(str(name))
            continue
        for path in after.get("accounts_created") or []:
            out[str(path)] = None
    return out


def _check_new_paths(session: Session, new: dict[str, NewAccount]) -> dict[str, Account]:
    """Refuse, before anything is written, two created accounts at one path
    or a path an account already has, unless an earlier run of this import
    created that account for the same file account (#859): then the entry
    finds it, and the result is those accounts by file account, for the
    caller to map instead of creating."""
    seen: dict[str, str] = {}
    found: dict[str, Account] = {}
    earlier: dict[str, set[str] | None] | None = None
    for name, account in new.items():
        assert account.path is not None
        if account.path in seen:
            raise LedgerError(
                f"{name!r} and {seen[account.path]!r} would both be created at {account.path}"
            )
        seen[account.path] = name
        try:
            there = ledger_service.account_by_path(session, account.path)
        except NotFoundError:
            continue
        if earlier is None:
            earlier = _created_earlier(session)
        created_for = earlier.get(account.path, set())
        if (
            account.path in earlier
            and (created_for is None or name in created_for)
            and not there.is_virtual
            and there.type == account.type
        ):
            found[name] = there
            continue
        raise LedgerError(
            f"cannot create {name!r} at {account.path}: an account is already there. "
            "Map the file account to it, or give another path"
        )
    return found


def _settle_found(mapping: "_Mapping", found: dict[str, Account]) -> None:
    """Map each file account whose account an earlier run created to it."""
    for name, account in found.items():
        del mapping.new[name]
        mapping.existing[name] = str(account.id)
        mapping.found[name] = account.path


def _existing_accounts(
    session: Session, source: quicken_mac.QuickenFile
) -> dict[str, dict[str, Any]]:
    """Per file account, the Purser account its suggested path or its name
    already finds (#852): ``{id, path, match, closed, review}``, ``match``
    being ``path`` or ``name``. A name shared by several accounts finds none.

    The path is made from the name, so either match says only that the two
    are called alike. ``review`` (#895) is a sentence when that is not
    enough to call them one account: one is closed and the other is open
    (a card closed years ago in the file and today's card in Purser carry
    the same name more often than not). Such a match is a suggestion to
    confirm; ``--write-request`` does not map it."""
    real = list(session.execute(select(Account).where(Account.is_virtual.is_(False))).scalars())
    by_path = {account.path: account for account in real}
    by_name: dict[str, list[Account]] = defaultdict(list)
    for account in real:
        by_name[account.name.strip().casefold()].append(account)
    out: dict[str, dict[str, Any]] = {}
    for file_account in source.accounts:
        path = suggested_path(file_account.name, file_account.suggested_type)
        match = "path"
        hit = by_path.get(path) if path else None
        if hit is None:
            named = by_name.get(file_account.name.strip().casefold(), [])
            hit, match = (named[0], "name") if len(named) == 1 else (None, match)
        if hit is not None:
            out[file_account.name] = {
                "id": str(hit.id),
                "path": hit.path,
                "match": match,
                "closed": hit.closed_at is not None,
                "review": _match_review(file_account, hit, match),
            }
    return out


def _match_review(file_account: quicken_mac.QuickenAccount, hit: Account, match: str) -> str | None:
    """Why a match by path or name needs a person's confirmation (#895), or
    None. Only the open and closed states are compared: they are facts both
    sides record, and a closed account and an open one are two accounts
    unless the person says otherwise."""
    how = "its suggested path" if match == "path" else "its name"
    feed = " and has a bank feed" if hit.connection_id is not None else ""
    if file_account.closed and hit.closed_at is None:
        return (
            f"closed in the file, but {hit.path}, found by {how} alone, is open{feed}: "
            "confirm they are one account before mapping it"
        )
    if not file_account.closed and hit.closed_at is not None:
        return (
            f"open in the file, but {hit.path}, found by {how} alone, is closed: "
            "confirm they are one account before mapping it"
        )
    return None


# ---------------------------------------------------------------------------
# What the file knows
# ---------------------------------------------------------------------------


def _history(rows: list[core_qif.QifTransaction]) -> list[core_qif.QifTransaction]:
    """A file account's register history: no reminders, no investment rows."""
    return [t for t in rows if not t.scheduled and not t.investment]


def _category_details(
    parsed: core_qif.QifFile,
    source: quicken_mac.QuickenFile,
    options: dict[str, QifAccountOptions],
    category_map: dict[str, str],
    session: Session,
    balance_only: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Per file category: its lines, their total, and the category path each
    resolves to under the request. An unmapped category takes the root of the
    row it is on (``income`` for money in, ``expenses`` for money out), as
    every manual import does, so one that is used both ways resolves to two
    paths; ``suggested_path`` is the single path its Quicken kind implies,
    ready to put in ``category_map``.

    This is the file's own categorization under ``category_map``, over every
    line of the file. What a request's ``category_overrides`` move away from a
    category is in the shared preview's ``category_summary`` (decision 166),
    which counts the lines this run writes.

    A category the request names in ``balance_only_categories`` (#983)
    resolves to the balance-adjustments category, ``balance_only`` true.
    ``error`` also carries the refusal of a ``category_map`` target the
    commit refuses before it starts (#984): a path under ``equity``, an
    account, a new path outside ``income`` and ``expenses``; such an entry
    is listed even when no line uses it."""
    # category -> path -> [lines, total]
    usage: dict[str, dict[str, list[Any]]] = defaultdict(dict)
    errors: dict[str, str] = qif_import.category_map_errors(session, category_map)
    resolved_map = qif_import.balance_map(category_map, balance_only)

    def note(category: str | None, raw: Decimal, invert: bool) -> None:
        if category is None:
            return
        amount = -raw if invert else raw
        try:
            path = qif_import.category_path(category, amount, resolved_map)
        except LedgerError as exc:
            errors.setdefault(category, str(exc))
            path = ""
        slot = usage[category].setdefault(path, [0, ZERO])
        slot[0] += 1
        slot[1] += amount

    for name, rows in parsed.transactions.items():
        invert = qif_import._options_for(options, name).invert
        for t in _history(rows):
            if t.splits:
                for line in t.splits:
                    if line.transfer_account is None:
                        note(line.category, line.amount, invert)
            elif t.transfer_account is None:
                note(t.category, t.amount, invert)

    paths = {path for by_path in usage.values() for path in by_path if path}
    existing = (
        set(session.execute(select(Account.path).where(Account.path.in_(paths))).scalars())
        if paths
        else set()
    )
    out: list[dict[str, Any]] = []
    for category in errors:
        usage.setdefault(category, {})
    for category in sorted(usage):
        by_path = usage[category]
        kind = source.category_kinds.get(category)
        suggestion: str | None = None
        if kind is not None:
            try:
                labels = [core.path_label(part) for part in category.split(":")]
            except ValueError:
                labels = []
            if labels:
                suggestion = ".".join(["income" if kind == "income" else "expenses", *labels])
        out.append(
            {
                "name": category,
                "kind": kind,
                "entries": sum(slot[0] for slot in by_path.values()),
                "total": _money(sum((slot[1] for slot in by_path.values()), ZERO)),
                "mapped": category in category_map,
                "balance_only": category in balance_only,
                "resolves_to": [
                    {
                        "path": path,
                        "entries": slot[0],
                        "total": _money(slot[1]),
                        "exists": path in existing,
                    }
                    for path, slot in sorted(by_path.items())
                    if path
                ],
                "suggested_path": suggestion,
                "error": errors.get(category),
            }
        )
    return out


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
    _settle_found(mapping, _check_new_paths(session, mapping.new))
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
    line, and the file's split row is new to the ledger beside them. Read
    before the commit; the commit's result repeats what its preview said."""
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
        for when, amount in session.execute(stmt):
            if _month(when) in added:
                held[_month(when)].append(Decimal(amount))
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
    category_map: dict[str, str] | None = None,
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
    _settle_found(mapping, _check_new_paths(session, mapping.new))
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
    existing_accounts = _existing_accounts(session, source)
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
        "warnings": [*file_warnings(source), *_overlap_warnings(overlaps)],
        "overlaps": overlaps,
        "category_details": _category_details(
            parsed, source, options, category_map, session, balance_names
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


def _unmapped(parsed: core_qif.QifFile, mapping: _Mapping) -> list[str]:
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
    category_map: dict[str, str] | None = None,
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
    _settle_found(mapping, _check_new_paths(session, mapping.new))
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
        "warnings": [*file_warnings(source), *_overlap_warnings(overlaps)],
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
