"""What every import preview offers for mapping a file (issue #820, #842
item 4, decision 204): the Purser account a file account's suggested path or
name already finds, accounts to create at the commit, each file category in
one shape with the one existing category of the same name, and the request
to start from (``suggested_request``), so the Import page, an agent and
``purser import-quicken --write-request`` start the same way.

QIF, CSV and the Quicken for Mac data file share all of it. The QIF and CSV
routes call :func:`preview_file` and :func:`import_file`; the Quicken
service (``purser.quicken_import``) calls the pieces itself.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clock, qif_import
from purser import ledger as ledger_service
from purser.core import import_overrides as core_overrides
from purser.core import ledger as core
from purser.core import qif as core_qif
from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME
from purser.ledger import LedgerError, NotFoundError
from purser.models import Account, ApiToken, AuditLog
from purser.qif_import import NewAccount, QifAccountOptions, UnclearedRule, UnclearedRules

ZERO = Decimal(0)

# Types whose balance is money owed: a new account for one is suggested
# under ``liabilities``, any other under ``assets``.
_LIABILITY_TYPES = frozenset({"credit_card", "loan"})

# The single-account form of a QIF or CSV file: a bank's own export names no
# account, so nothing can be matched or created for it on its name.
DEFAULT_ACCOUNT = core_qif.DEFAULT_ACCOUNT

# How long uncleared rows wait before the starting request of a Quicken file
# posts them (decision 204): older ones were never going to clear.
UNCLEARED_DAYS = 90

# Categories a same-name match never suggests: the placeholders "No category"
# already names, and the balance-adjustments category.
_NOT_SUGGESTED = frozenset(
    {UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME, ledger_service.BALANCE_ADJUSTMENTS_PATH}
)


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


# ---------------------------------------------------------------------------
# Old uncleared rows (#810, #850; all three formats, decision 204)
# ---------------------------------------------------------------------------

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
    before: date | str | None = None

    def rule(self, cutoff: date | None, where: str) -> UnclearedRule | None:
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
            return UnclearedRule(before=cutoff or date.max, action=self.action)
        if not isinstance(self.before, date):
            raise LedgerError(f"{where}.before is a date or {CUTOFF!r}")
        return UnclearedRule(before=self.before, action=self.action)


def uncleared_rules(
    names: Sequence[str],
    options: Mapping[str, QifAccountOptions],
    old_uncleared: OldUncleared | None,
    by_account: Mapping[str, OldUncleared] | None,
) -> UnclearedRules | None:
    """The request's uncleared rules, resolved per file account: an account's
    own entry, else the request-wide rule. ``cutoff`` and ``days`` are read
    here, so the planner only ever sees dates."""
    by_account = by_account or {}
    for name in by_account:
        if name not in names:
            raise LedgerError(
                f"account_options[{name!r}].uncleared: the file has no account named {name!r}"
            )
    if old_uncleared is None and not by_account:
        return None
    resolved: dict[str, UnclearedRule | None] = {}
    for name in names:
        cutoff = qif_import._options_for(dict(options), name).cutoff
        if name in by_account:
            resolved[name] = by_account[name].rule(cutoff, f"account_options[{name!r}].uncleared")
        elif old_uncleared is not None:
            resolved[name] = old_uncleared.rule(cutoff, "uncleared_older_than")
    return UnclearedRules(default=None, by_account=resolved)


# ---------------------------------------------------------------------------
# Targets: an account, one to create, or none
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CreateAccount:
    """An ``account_map`` entry that creates the Purser account at the
    commit. Unset fields default: the name to the file account's, the type
    to the one suggested for it, the path to :func:`suggested_path`."""

    name: str | None = None
    type: str | None = None
    path: str | None = None


Target = str | CreateAccount | None


@dataclass(frozen=True)
class FileAccount:
    """What the mapping needs to know of one file account: the Purser type
    suggested for it (None: the file's type is not one Purser knows,
    ``file_type`` names it), its currency, and whether the file marks it
    closed (None: the file does not say)."""

    name: str
    suggested_type: str | None
    file_type: str
    currency: str = "USD"
    closed: bool | None = None


@dataclass
class Targets:
    existing: dict[str, str]  # file account -> account ref
    new: dict[str, NewAccount]  # file account -> account to create
    skip: frozenset[str]  # file accounts mapped to None
    # file account -> path of the account a ``create`` entry found, because an
    # earlier run of the same import created it (#859)
    found: dict[str, str] = field(default_factory=dict)


def split_targets(
    account_map: Mapping[str, Target], accounts: Mapping[str, FileAccount]
) -> Targets:
    """The request's ``account_map`` as existing targets, accounts to create
    and accounts left out. A ``create`` entry is checked here, before any
    work: its type must be one Purser knows, and a path must be made."""
    qif_import.check_request_accounts(account_map)
    existing: dict[str, str] = {}
    new: dict[str, NewAccount] = {}
    skip: set[str] = set()
    for name, target in account_map.items():
        if target is None:
            skip.add(name)
        elif isinstance(target, CreateAccount):
            new[name] = _new_account(name, target, accounts.get(name))
        else:
            existing[name] = target
    return Targets(existing=existing, new=new, skip=frozenset(skip))


def _new_account(name: str, target: CreateAccount, file_account: FileAccount | None) -> NewAccount:
    if file_account is None:
        raise LedgerError(f"the file has no account named {name!r}")
    real = ", ".join(sorted(ledger_service.REAL_TYPES))
    account_type = target.type or file_account.suggested_type
    if account_type is None:
        raise LedgerError(
            f"cannot create {name!r} without a type: its type {file_account.file_type!r} is not "
            f"one Purser knows. Give the account to create a type ({real}), map it to an "
            "existing account, or leave it out"
        )
    if account_type not in ledger_service.REAL_TYPES:
        raise LedgerError(f"cannot create {name!r} as {account_type!r}: choose one of {real}")
    label = target.name or (None if name == DEFAULT_ACCOUNT else name)
    if label is None:
        raise LedgerError(
            "the file names no account: give the account to create a name, or map the file "
            "to an existing account"
        )
    path = target.path or suggested_path(label, account_type)
    if path is None:
        raise LedgerError(
            f"no account path can be made from the name {label!r}; "
            "give the account to create a path"
        )
    return NewAccount(name=label, type=account_type, path=path, currency=file_account.currency)


def _created_earlier(session: Session, fmt: str) -> dict[str, set[str] | None]:
    """The accounts earlier imports of this format created: path -> the file
    accounts each was created for (None when the run predates that record,
    which then kept the paths only). Read from the imports' audit rows."""
    out: dict[str, set[str] | None] = {}
    rows = session.execute(
        select(AuditLog.before_after).where(
            AuditLog.action == f"{fmt}.import", AuditLog.kind == "change"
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


def check_new_paths(
    session: Session, new: Mapping[str, NewAccount], fmt: str
) -> dict[str, Account]:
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
            earlier = _created_earlier(session, fmt)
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


def settle_found(targets: Targets, found: Mapping[str, Account]) -> None:
    """Map each file account whose account an earlier run created to it."""
    for name, account in found.items():
        del targets.new[name]
        targets.existing[name] = str(account.id)
        targets.found[name] = account.path


# ---------------------------------------------------------------------------
# Accounts the ledger already has
# ---------------------------------------------------------------------------


def existing_accounts(
    session: Session, accounts: Iterable[FileAccount]
) -> dict[str, dict[str, Any]]:
    """Per file account, the Purser account its suggested path or its name
    already finds (#852): ``{id, path, match, closed, review}``, ``match``
    being ``path`` or ``name``. A name shared by several accounts finds none.

    The path is made from the name, so either match says only that the two
    are called alike. ``review`` (#895) is a sentence when that is not
    enough to call them one account: one is closed and the other is open (a
    card closed years ago in the file and today's card in Purser carry the
    same name more often than not). Such a match is a suggestion to confirm;
    the starting request does not map it."""
    real = list(session.execute(select(Account).where(Account.is_virtual.is_(False))).scalars())
    by_path = {account.path: account for account in real}
    by_name: dict[str, list[Account]] = defaultdict(list)
    for account in real:
        by_name[account.name.strip().casefold()].append(account)
    out: dict[str, dict[str, Any]] = {}
    for file_account in accounts:
        if file_account.name == DEFAULT_ACCOUNT:
            continue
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
                "review": _match_review(file_account.closed, hit, match),
            }
    return out


def _match_review(closed_in_file: bool | None, hit: Account, match: str) -> str | None:
    """Why a match by path or name needs a person's confirmation (#895), or
    None. Only the open and closed states are compared: they are facts both
    sides record, and a closed account and an open one are two accounts
    unless the person says otherwise: here, a file account closed in the
    file and an open Purser account. A closed Purser account is decided by
    what the import would write to it (:func:`settle_closed_matches`)."""
    how = "its suggested path" if match == "path" else "its name"
    feed = " and has a bank feed" if hit.connection_id is not None else ""
    if closed_in_file is True and hit.closed_at is None:
        return (
            f"closed in the file, but {hit.path}, found by {how} alone, is open{feed}: "
            "confirm they are one account before mapping it"
        )
    # A closed Purser account is settled by what the import would write to
    # it, once the preview has counted that (:func:`settle_closed_matches`).
    return None


# The counts of rows or legs the plan books on a file account.
_WRITES = (
    "would_import",
    "transfers",
    "opening_balances",
    "one_leg_transfers",
    "promoted",
    "completed_transfers",
)


def settle_closed_matches(accounts: Sequence[dict[str, Any]]) -> None:
    """A file account matched to a CLOSED Purser account, every format
    (#1106 review): when the plan writes nothing to it (its rows are there
    already: a re-import), the match stands and is mapped, so a re-import
    never creates an empty twin; when it would write rows, ``review`` says
    so: the ledger takes no row on a closed account, and the person decides
    (reopen it, create another, or leave this one out). An account named
    only in transfers takes rows through the other account's transfers, so
    its closed match always needs the person. The preview's own counts
    decide: an account the request does not map is planned all the same."""
    for entry in accounts:
        existing = entry.get("existing_account")
        if existing is None or not existing["closed"] or existing["review"]:
            continue
        if entry.get("transfers_only") or any(entry["counts"][key] for key in _WRITES):
            existing["review"] = (
                f"{existing['path']} is closed and takes no new rows: reopen it to import "
                "into it, create another account, or leave this one out"
            )


# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------


def _history(rows: list[core_qif.QifTransaction]) -> list[core_qif.QifTransaction]:
    """A file account's register history: no reminders, no investment rows."""
    return [t for t in rows if not t.scheduled and not t.investment]


def category_details(
    session: Session,
    parsed: core_qif.QifFile,
    options: Mapping[str, QifAccountOptions],
    category_map: Mapping[str, str | None],
    balance_only: Collection[str] = frozenset(),
    *,
    errors: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Per file category: its lines, their total, and the category path each
    resolves to under the request. An unmapped category takes one root for
    all its lines (#821): the one its file kind gives, else ``income`` when
    its lines bring money in overall, ``expenses`` otherwise; a refund lands
    in its purchases' category. ``suggested_path`` is the single path its
    kind implies, ready to put in ``category_map``. A null ``category_map``
    entry ("No category") resolves to the placeholder of each line's sign.

    ``existing_category`` (decision 204) is the one existing category whose
    name is the file category's last name part, under the root its lines
    resolve to, when its own path does not exist yet and the request does
    not map it: "Auto:Fuel" and an existing "Transportation > Fuel". Two
    categories of that name, or none, and there is no suggestion.

    This is the file's own categorization under ``category_map``, over every
    line of the file. What a request's ``category_overrides`` move away from
    a category is in the shared preview's ``category_summary`` (decision
    166), which counts the lines this run writes.

    A category the request names in ``balance_only_categories`` (#983)
    resolves to the balance-adjustments category, ``balance_only`` true.
    ``error`` also carries the refusal of a ``category_map`` target the
    commit refuses before it starts (#984): a path under ``equity``, an
    account, a new path outside ``income`` and ``expenses``; such an entry
    is listed even when no line uses it. A caller that has checked the map
    already passes its ``errors``: the targets are then not looked up again
    (#1006)."""
    options = dict(options)
    # category -> path -> [lines, total]
    usage: dict[str, dict[str, list[Any]]] = defaultdict(dict)
    errors = dict(
        qif_import.category_map_errors(session, category_map) if errors is None else errors
    )
    resolved_map = qif_import.rooted_map(
        qif_import.file_category_lines(parsed, options),
        parsed.category_kinds,
        qif_import.balance_map(category_map, frozenset(balance_only)),
    )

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
    named = _categories_by_name(session)
    out: list[dict[str, Any]] = []
    for category in errors:
        usage.setdefault(category, {})
    for category in sorted(usage):
        by_path = usage[category]
        kind = parsed.category_kinds.get(category)
        suggestion: str | None = None
        if kind is not None:
            try:
                labels = [core.path_label(part) for part in category.split(":")]
            except ValueError:
                labels = []
            if labels:
                suggestion = ".".join(["income" if kind == "income" else "expenses", *labels])
        resolves_to = [
            {"path": path, "entries": slot[0], "total": _money(slot[1]), "exists": path in existing}
            for path, slot in sorted(by_path.items())
            if path
        ]
        mapped = category in category_map
        same_name: dict[str, str] | None = None
        if (
            not mapped
            and category not in balance_only
            and category not in errors
            and resolves_to
            and not all(target["exists"] for target in resolves_to)
        ):
            roots = {str(target["path"]).split(".")[0] for target in resolves_to}
            leaf = category.split(":")[-1].strip().casefold()
            hits = [hit for hit in named.get(leaf, []) if hit.path.split(".")[0] in roots]
            if len(hits) == 1:
                same_name = {"path": hits[0].path, "name": hits[0].name}
        out.append(
            {
                "name": category,
                "kind": kind,
                "entries": sum(slot[0] for slot in by_path.values()),
                "total": _money(sum((slot[1] for slot in by_path.values()), ZERO)),
                "mapped": mapped,
                "balance_only": category in balance_only,
                "resolves_to": resolves_to,
                "suggested_path": suggestion,
                "existing_category": same_name,
                "error": errors.get(category),
            }
        )
    return out


def _categories_by_name(session: Session) -> dict[str, list[Account]]:
    """The ledger's categories by name, case and surrounding space ignored,
    without the roots, the placeholders and the balance-adjustments
    category."""
    out: dict[str, list[Account]] = defaultdict(list)
    rows = session.execute(
        select(Account).where(Account.type.in_(("category_income", "category_expense")))
    ).scalars()
    for account in rows:
        # A root (`income`, `expenses`) is never "the category of that name".
        if account.path not in _NOT_SUGGESTED and "." in account.path:
            out[account.name.strip().casefold()].append(account)
    return out


def _money(value: Decimal) -> str:
    return str(core.quantize(value))


def suggested_category_map(
    given: Mapping[str, str | None] | None, details: Sequence[Mapping[str, Any]]
) -> dict[str, str | None]:
    """The request's ``category_map``, with each category it does not map
    sent to the existing category of the same name (decision 204)."""
    out: dict[str, str | None] = dict(given or {})
    for row in details:
        if row["name"] not in out and row["existing_category"] is not None:
            out[row["name"]] = row["existing_category"]["path"]
    return out


# ---------------------------------------------------------------------------
# QIF and CSV
# ---------------------------------------------------------------------------


def transfer_only_names(parsed: core_qif.QifFile) -> list[str]:
    """The accounts a QIF or CSV file names only in its transfers
    (`[Savings]`), with no register of their own: a one-account export
    with transfers names the other accounts this way. Sorted."""
    named: set[str] = set()
    for rows in parsed.transactions.values():
        for t in rows:
            if t.investment or t.scheduled:
                continue
            if t.transfer_account:
                named.add(t.transfer_account)
            named.update(line.transfer_account for line in t.splits if line.transfer_account)
    return sorted(named - set(parsed.transactions))


def _file_accounts(parsed: core_qif.QifFile) -> dict[str, FileAccount]:
    """The file's accounts, and those its transfers name without a register
    of their own (which a request may map, create or leave out to take
    that transfer's other side). The file's type, else checking, as the
    preview lists it. A `create` for any other name is refused."""
    types = dict(parsed.accounts)
    return {
        name: FileAccount(name=name, suggested_type=types.get(name, "checking"), file_type="")
        for name in [*parsed.transactions, *transfer_only_names(parsed)]
    }


def preview_file(
    session: Session,
    content: str,
    *,
    fmt: str,
    date_format: str,
    account_map: Mapping[str, Target],
    account_options: dict[str, QifAccountOptions],
    category_overrides: Sequence[core_overrides.Override],
    category_map: Mapping[str, str | None],
    balance_only_categories: Collection[str] | None,
    column_map: dict[str, str] | None = None,
    old_uncleared: OldUncleared | None = None,
    uncleared_by_account: Mapping[str, OldUncleared] | None = None,
) -> dict[str, Any]:
    """The QIF or CSV preview (``qif_import.preview``) under a request whose
    ``account_map`` may create accounts or leave them out, with what the
    Import page maps from: per account ``existing_account``,
    ``will_create`` and ``found_created``; ``category_details``; and
    ``suggested_request``. Writes nothing."""
    qif_import.check_category_map(session, category_map)
    parsed = qif_import._parse_content(
        content, fmt=fmt, date_format=date_format, column_map=column_map
    )
    files = _file_accounts(parsed)
    targets = split_targets(account_map, files)
    settle_found(targets, check_new_paths(session, targets.new, fmt))
    rules = uncleared_rules(list(files), account_options, old_uncleared, uncleared_by_account)
    result = qif_import.preview(
        session,
        content,
        date_format=date_format,
        account_map=targets.existing,
        account_options=account_options,
        category_overrides=category_overrides,
        fmt=fmt,
        column_map=column_map,
        skip=targets.skip,
        parsed=parsed,
        planned=frozenset(targets.new),
        uncleared_rule=rules,
        balance_only_categories=balance_only_categories,
        category_map=category_map,
    )
    # An account the file names only in a transfer: a row of its own, with
    # nothing of its own to import, so it can be mapped (#1106 review).
    for name in transfer_only_names(parsed):
        ref = targets.existing.get(name)
        account = ledger_service.resolve_account(session, ref) if ref is not None else None
        result["accounts"].append(
            {
                "name": name,
                "type": files[name].suggested_type,
                "mapped": (
                    {"id": str(account.id), "path": account.path, "type": account.type}
                    if account is not None
                    else None
                ),
                "transactions": 0,
                "default_cutoff": None,
                "counts": qif_import._Counts().as_dict(),
                "sign": {"positive": "0", "negative": "0", "net": "0", "suspect": False},
                "transfers_only": True,
            }
        )
    matches = existing_accounts(session, files.values())
    for entry in result["accounts"]:
        name = entry["name"]
        new = targets.new.get(name)
        entry["existing_account"] = matches.get(name)
        entry["will_create"] = (
            {"name": new.name, "type": new.type, "path": new.path} if new is not None else None
        )
        entry["found_created"] = targets.found.get(name)
        entry["suggested_path"] = (
            None if name == DEFAULT_ACCOUNT else suggested_path(name, files[name].suggested_type)
        )
    settle_closed_matches(result["accounts"])
    balance_names = qif_import.check_balance_only(balance_only_categories, category_map)
    # The map was checked above, refused on any error: none to look up again.
    result["category_details"] = category_details(
        session, parsed, account_options, category_map, balance_names, errors={}
    )
    result["suggested_request"] = {
        "account_map": _suggested_account_map(account_map, result["accounts"], parsed),
        "category_map": suggested_category_map(category_map, result["category_details"]),
        "account_options": {},
    }
    result["suggested_request"]["account_options"] = _suggested_options(
        session, fmt, account_options, result["suggested_request"]["account_map"], parsed
    )
    # Decision 204 (3), every format: post uncleared rows older than 90 days,
    # as a date, when the file has any; the route keeps the request's own rule.
    before = clock.ledger_today() - timedelta(days=UNCLEARED_DAYS)
    result["suggested_request"]["uncleared_older_than"] = (
        {"before": before.isoformat(), "action": "post"}
        if old_uncleared_rows(parsed, before)
        else None
    )
    return result


def old_uncleared_rows(parsed: core_qif.QifFile, before: date) -> bool:
    """Whether the file holds a row the planner reads as uncleared dated
    before ``before``: an unmarked row of an account that marks at least one
    row cleared (an account with no marks carries no clearing information,
    decision 60, and every row of it counts as cleared)."""
    for name, rows in parsed.transactions.items():
        history = [t for t in rows if not t.investment and not t.scheduled]
        if any(t.cleared for t in history) and any(
            # An opening balance always posts: the rule would change nothing.
            not t.cleared and t.date < before and not (t.opening or t.transfer_account == name)
            for t in history
        ):
            return True
    return False


def _target_out(target: Target) -> Any:
    if isinstance(target, CreateAccount):
        return {
            "create": {
                key: value
                for key, value in (
                    ("name", target.name),
                    ("type", target.type),
                    ("path", target.path),
                )
                if value is not None
            }
        }
    return target


def _suggested_account_map(
    given: Mapping[str, Target], accounts: Sequence[Mapping[str, Any]], parsed: core_qif.QifFile
) -> dict[str, Any]:
    """The request's ``account_map``, with each file account it does not
    name filled in: the account its path or name finds (when nothing needs
    confirming), else one to create at its type and suggested path. A
    match to confirm (a closed Purser account) is set to be created when it
    was found by name, and left out when its path is the suggested one, as
    for a Quicken file. An account the file names only in its transfers
    goes to the account its name finds, else is left out (the transfer then
    books one-sided). An investment account is left out (its records never
    import). A second account whose suggested path another already takes
    ("Joint Checking", "Joint-Checking") is left out (null), and a file that
    names no account is not mapped: the person decides both."""
    out = {name: _target_out(target) for name, target in given.items()}
    taken = {
        target.path or suggested_path(target.name or name, target.type)
        for name, target in given.items()
        if isinstance(target, CreateAccount)
    }
    for entry in accounts:
        name = entry["name"]
        if name in out or name == DEFAULT_ACCOUNT:
            continue
        existing = entry["existing_account"]
        if name in parsed.investment_accounts:
            out[name] = None
            continue
        if existing is not None and existing["review"] is None:
            out[name] = existing["path"]
            continue
        if entry.get("transfers_only"):
            out[name] = None
            continue
        if existing is not None and existing["closed"]:
            continue  # rows to write to a closed account: the person decides
        if existing is not None and existing["match"] == "path":
            out[name] = None
            continue
        path = suggested_path(name, entry["type"])
        if path is not None and path in taken:
            out[name] = None  # another account of the file takes that path
        elif path is not None:
            taken.add(path)
            out[name] = {"create": {"name": name, "type": entry["type"], "path": path}}
    return out


def _suggested_options(
    session: Session,
    fmt: str,
    given: Mapping[str, QifAccountOptions],
    account_map: Mapping[str, Any],
    parsed: core_qif.QifFile,
) -> dict[str, dict[str, Any]]:
    """The request's ``account_options``, with each account it does not name
    given what the preview suggests for the target the map gives it: the
    feed's cutoff (its earliest row less the format's margin) and invert
    when the signs look reversed for that type. Only what differs from no
    option is written. An account mapped to a closed Purser account gets
    none: the match was judged on the plan without options."""
    out: dict[str, dict[str, Any]] = {
        name: {"cutoff": opt.cutoff.isoformat() if opt.cutoff else None, "invert": opt.invert}
        for name, opt in given.items()
    }
    for name, target in account_map.items():
        if name in out or target is None:
            continue
        cutoff: str | None = None
        if isinstance(target, dict):
            account_type: str | None = target["create"].get("type")
        else:
            try:
                account = ledger_service.resolve_account(session, target)
            except LedgerError:
                continue
            if account.closed_at is not None:
                # A closed match was judged on the plan without options
                # (settle_closed_matches): an `invert` or a cutoff would
                # change what that plan writes (#1106 review, round 3).
                continue
            account_type = account.type
            earliest = qif_import._earliest_feed_date(session, account.id)
            if earliest is not None:
                cutoff = (earliest - qif_import.cutoff_margin(fmt)).isoformat()
        invert = bool(
            qif_import._sign_block(parsed.transactions.get(name, []), mapped_type=account_type)[
                "suspect"
            ]
        )
        if cutoff is not None or invert:
            out[name] = {"cutoff": cutoff, "invert": invert}
    return out


def import_file(
    session: Session,
    content: str,
    *,
    fmt: str,
    date_format: str,
    account_map: Mapping[str, Target],
    account_options: dict[str, QifAccountOptions],
    category_overrides: Sequence[core_overrides.Override],
    category_map: Mapping[str, str | None],
    balance_only_categories: Collection[str] | None,
    token: ApiToken | None,
    column_map: dict[str, str] | None = None,
    old_uncleared: OldUncleared | None = None,
    uncleared_by_account: Mapping[str, OldUncleared] | None = None,
) -> dict[str, Any]:
    """Import a QIF or CSV file under a request whose ``account_map`` may
    create accounts (each audited ``account.create``, listed in
    ``accounts_created``) or leave them out. The same request again creates
    nothing: a ``create`` entry finds the account its first run created."""
    qif_import.check_category_map(session, category_map)
    parsed = qif_import._parse_content(
        content, fmt=fmt, date_format=date_format, column_map=column_map
    )
    files = _file_accounts(parsed)
    targets = split_targets(account_map, files)
    settle_found(targets, check_new_paths(session, targets.new, fmt))
    rules = uncleared_rules(list(files), account_options, old_uncleared, uncleared_by_account)
    result = qif_import.import_qif(
        session,
        content=content,
        account_map=targets.existing,
        category_map=dict(category_map),
        category_overrides=category_overrides,
        balance_only_categories=balance_only_categories,
        date_format=date_format,
        account_options=account_options,
        fmt=fmt,
        column_map=column_map,
        skip=targets.skip,
        parsed=parsed,
        new_accounts=targets.new,
        uncleared_rule=rules,
        token=token,
    )
    result.setdefault("accounts_created", [])
    return result


# ---------------------------------------------------------------------------
# The Quicken data file's starting request
# ---------------------------------------------------------------------------


def quicken_suggested_request(
    session: Session, given: Mapping[str, Any], preview: Mapping[str, Any], *, admin: bool = True
) -> dict[str, Any]:
    """The request to start a Quicken for Mac import from (#852, decision
    204): ``given`` (the request the preview ran, as JSON) with what it does
    not say filled in, so the page, an agent and ``--write-request`` start
    the same way.

    An account the request maps keeps its target, written as the preview
    resolved it. Every other file account with register history is mapped
    to the Purser account its suggested path or its name already finds, else created at
    the suggested type and path. A match the preview flags for ``review``
    (#895: one of the two closed, the other open) is not written: the
    account is set to be created at its suggested path, as when nothing
    matched, or left out (null) when that path is the matched account's
    own, with a note in ``review``. An account of a type Purser does not
    know is left out until the person picks one. An account closed in the
    file whose uncleared rows would land expected gets its own rule posting
    them (#850).

    With the preview's investment half: each investment account with
    history goes to the brokerage account at its suggested path when Purser
    has one, else is created there. Each category the request does not map
    goes to the existing category of the same name (``existing_category``).
    An account the map sends to an account a feed covers gets the cutoff
    the preview suggests for it, so the file's rows never land beside the
    feed's. ``close_closed`` is on and uncleared rows older than 90 days post, as
    Quicken counts them, unless the request says otherwise."""
    account_map: dict[str, Any] = dict(given.get("account_map") or {})
    account_options: dict[str, Any] = dict(given.get("account_options") or {})
    review: list[str] = []
    # Paths the request's own `create` entries take, as the preview resolved them.
    taken = {a["will_create"]["path"] for a in preview["accounts"] if a["will_create"]}

    def create_or_leave_out(name: str, create: dict[str, Any]) -> bool:
        """Set ``create`` unless another account of the file takes its
        path; then leave it out with a note. True when it was set."""
        path = create["create"]["path"]
        if path in taken:
            account_map[name] = None
            review.append(
                f"{name}: its suggested path {path} is another file account's. Written left "
                "out (null); give it a path or map it."
            )
            return False
        taken.add(path)
        account_map[name] = create
        return True

    for account in preview["accounts"]:
        name = account["name"]
        if (
            name not in account_options
            and account["closed"]
            and account["counts"]["uncleared"]
            and account["last_date"]
        ):
            last = date.fromisoformat(account["last_date"])
            if account["closed_on"]:
                last = max(last, date.fromisoformat(account["closed_on"]))
            account_options[name] = {
                "uncleared": {"before": (last + timedelta(days=1)).isoformat(), "action": "post"}
            }
        # What the request already says, as the preview resolved it: a
        # `create` an earlier run answered is that account now (#859).
        if account["skipped"]:
            account_map[name] = None
            continue
        if account["mapped"] is not None:
            account_map[name] = account["mapped"]["path"]
            continue
        if account["will_create"] is not None:
            account_map[name] = {"create": account["will_create"]}
            continue
        if name in account_map or account["investment"] or account["transactions"] == 0:
            continue
        existing = account.get("existing_account")
        create = {
            "create": {
                "name": name,
                "type": account["suggested_type"],
                "path": account["suggested_path"],
            }
        }
        if existing is not None and not existing.get("review"):
            account_map[name] = existing["path"]
        elif existing is not None and existing["closed"]:
            # Rows to write to a closed Purser account: not mapped, not
            # created; the person decides (#1106 review).
            review.append(
                f"{name}: {existing['review']}. Not written: map it, give it a `create` "
                "entry or leave it out (null)."
            )
        elif existing is not None:
            creatable = existing["match"] == "name" and account["suggested_type"] is not None
            if not creatable:
                account_map[name] = None
            elif not create_or_leave_out(name, create):
                continue
            written = (
                f"set to be created at {account['suggested_path']}"
                if creatable
                else "left out (null)"
            )
            review.append(
                f"{name}: {existing['review']}. Written {written}; map it to "
                f'"{existing["path"]}" instead if they are one account.'
            )
        elif account["suggested_type"] is None:
            # A Quicken type Purser does not know: the person decides. Left
            # out until they do, so the request is valid as written.
            account_map[name] = None
        elif account["suggested_path"] is None:
            review.append(
                f"{name}: no account path can be made from its name. Not written: map it, or "
                "give it a `create` entry with a path."
            )
        else:
            # Two accounts whose names make one path: the second is left out
            # for the person (#1106 review).
            create_or_leave_out(name, create)

    given_options = given.get("account_options") or {}
    for name, target in account_map.items():
        if isinstance(target, str) and name not in given_options:
            cutoff = _quicken_cutoff(session, target)
            if cutoff is not None:
                account_options[name] = {**account_options.get(name, {}), "cutoff": cutoff}

    # The categories only the person can place (#1106 review): named here
    # too, so `review` lists everything the request leaves open.
    category_map = suggested_category_map(given.get("category_map"), preview["category_details"])
    balance_only = set(given.get("balance_only_categories") or [])
    for row in preview["category_details"]:
        if row["error"] and row["name"] not in category_map and row["name"] not in balance_only:
            review.append(
                f'category "{row["name"]}": its name cannot become a category. Map it in '
                "`category_map` (null for No category)."
            )

    if admin:
        investments = _investment_accounts(session, account_map, preview.get("investments"))
    else:
        # Decision 204 (7): a member leaves the investment accounts out, or
        # asks an admin; only an admin creates or switches holdings accounts.
        # The investment part stays in the request, so an account the member
        # then maps to an existing brokerage account is imported (#1127
        # review).
        investments = 1 if preview.get("investments") else 0
        for account in (preview.get("investments") or {}).get("accounts", []):
            name = account["file_account"]
            if (account["share_changes"] or account["cash_lines"]) and name not in account_map:
                account_map[name] = None
                review.append(
                    f"{name}: an investment account, left out (null). Only an admin can import "
                    "its holdings: leave it out, or ask an admin to run the import."
                )
    request: dict[str, Any] = {
        # Not the overrides: they name payees, which a preview never echoes.
        **{key: value for key, value in given.items() if key != "category_overrides"},
        "account_map": account_map,
        "category_map": category_map,
        "account_options": account_options,
        "close_closed": given.get("close_closed", True),
        "uncleared_older_than": (
            given["uncleared_older_than"]
            if "uncleared_older_than" in given
            else {
                "before": (clock.ledger_today() - timedelta(days=UNCLEARED_DAYS)).isoformat(),
                "action": "post",
            }
        ),
        "investments": given.get("investments") if investments else None,
        "review": [*(given.get("review") or []), *review],
    }
    return request


def _quicken_cutoff(session: Session, ref: str) -> str | None:
    """The cutoff a Quicken preview suggests for a file account mapped to
    ``ref`` (#896): for an account a feed covers, the first row Purser holds
    on it from any source but a file import, else the feed's first row less
    the format's margin. None without a feed."""
    from purser.quicken_import import FORMAT, first_held_row

    try:
        account = ledger_service.resolve_account(session, ref)
    except LedgerError:
        return None
    earliest = qif_import._earliest_feed_date(session, account.id)
    if earliest is None:
        return None
    held = first_held_row(session, account.id)
    return (held or earliest - qif_import.cutoff_margin(FORMAT)).isoformat()


def _investment_accounts(
    session: Session, account_map: dict[str, Any], half: Mapping[str, Any] | None
) -> int:
    """Map each investment account with history the request does not name:
    the brokerage account at its suggested path when Purser has one, else
    one created there. Returns how many the request now maps."""
    if half is None:
        return 0
    brokerage = set(
        session.execute(
            select(Account.path).where(Account.type == "brokerage", Account.is_virtual.is_(False))
        ).scalars()
    )
    mapped = 0
    for account in half["accounts"]:
        name = account["file_account"]
        if not (account["share_changes"] or account["cash_lines"]):
            continue
        if name in account_map:
            mapped += account_map[name] is not None
            continue
        mapped += 1
        at = account["suggested_path"]
        if at is not None and at in brokerage:
            account_map[name] = at
        else:
            create: dict[str, Any] = {"name": name, "type": "brokerage"}
            if at is not None:
                create["path"] = at
            account_map[name] = {"create": create}
    return mapped
