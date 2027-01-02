"""QIF import service (v2): parse -> the same content-hash dedup pipeline as
SimpleFIN, with transfer-pair linking instead of duplicate rows.

v2 (issue #125) makes the import mapping-first and cutoff-aware so a manual
QIF export and the SimpleFIN feed can share one account without duplicating
the overlap window:

- Per-file-account **cutoffs**: a row is imported only when its date is
  *strictly older* than the account's cutoff (the feed owns everything from
  the cutoff forward). The server never imposes a cutoff that isn't in the
  request — the preview *suggests* one (`default_cutoff`), the caller decides.
- Per-file-account **invert**: flips every row's amount at consumption time,
  before hashing / category-root selection / transfer direction. `_transfer_hash`
  is abs()-based, so inversion is transfer-hash-neutral.
- **Split transfers** (older than one side's cutoff, inside the other) degrade
  to a one-leg flat transaction on the older side; the post-import
  ``auto_link_pass`` claims the feed counterpart later (DESIGN §5, §7.2).
- **Cleared flag + reminders** (issue #249, decision 60): a Quicken reminder
  row is not history and is skipped (``skipped_scheduled``); a row its file
  marks uncleared lands ``expected`` (counted ``uncleared``) — the bank has not
  seen it, so it forecasts and is matched like a schedule instance instead of
  inflating the posted balance. ``pending`` is deliberately not used: the feed's
  pending lifecycle (``feed/reconcile.py``) voids any import-origin pending in a
  sync window, whatever its source. A later file that marks such a row cleared
  posts it in place (counted ``promoted``, #310) — on accounts without a feed,
  whose matcher would otherwise settle it against the bank's row.
- **Identical rows** (issue #275, decision 68): the n-th row of a file that is
  identical to an earlier one (same content hash) is occurrence n, a distinct
  identity — two same-day coffees at one price import as two. Occurrence 1
  hashes exactly as before, so history already imported keeps its identity.

- **Split rows** (issue #274, decision 87): a QIF row's ``S``/``E``/``$``
  lines categorize it. Category lines become the category legs of one split
  transaction (one real leg plus N category legs; one line left is an
  ordinary flat row), identified by the row's flat hash over ``T`` so a file
  imported before splits were read dedups. Each transfer line ``S[X]`` is
  carved out as an ordinary transfer leg to X and pairs with X's mirror row
  through the symmetric transfer hash, so the money moves once (it used to
  move twice: the mirror formed its own transfer while the row stayed whole).
  A blank line, and whatever the lines leave unexplained, goes to the
  uncategorized placeholder, never to payee memory.
- **Investment sections** (issue #274, decision 84): records from a QIF
  ``!Type:Invst`` section are investment actions (Buy, Sell, Div, XIn, ...), not
  bank rows, so they are skipped and counted ``skipped_investment``. An
  investment account the request does not map is left out, like a skipped
  account: bank legs into it degrade to one-leg rows on the bank side. Mapped,
  bank legs into it still form two-leg transfers.

- **A source that links transfers and names opening balances** (issue #810,
  decision 168): a Quicken for Mac data file arrives already parsed
  (``fmt="quicken"``, ``core.quicken_mac``). A transfer leg that carries its
  other side's date (``peer_date``) is identified and booked on the earlier
  of the two, so sides dated apart are one transfer; a row flagged
  ``opening`` books as an opening balance under its flat hash; accounts can
  be created at commit (``new_accounts``). Repeats of one transfer identity
  are numbered in the order of both sides' dates, so each leg joins its own
  other side; an opening balance dedups against its other spelling through
  an alias hash; ``UnclearedRule`` posts or leaves out old uncleared rows
  (no rule: unchanged). For every input, a split's
  transfer line is not booked when the ledger already holds the row whole
  (an import that read it without its lines, as from a CSV export); a split
  row that nets to zero around transfer lines is decomposed, not skipped as
  a zero-amount row; two one-leg forms of different transfers that share
  a flat hash in one run are two rows (``_one_leg_hash``); and the two-leg
  guard's flat-hash check reads the ledger, not the run's own plan.

Preview is DB-aware but strictly read-only: it resolves the mapping, computes
per-account default cutoffs + a sign-diagnostic, and returns REAL dedup counts
by batch-checking content hashes. Investment lot history is explicitly OUT
(issue #8); investments are snapshot-forward from go-live.
"""

import hashlib
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import any_, func, literal, or_, select, text
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import ARRAY, DATE, TEXT
from sqlalchemy.orm import Session, aliased, selectinload

from purser import audit, balances, clearing, clock, crypto, events, import_tags
from purser import ledger as ledger_service
from purser.admin import security
from purser.config import get_settings
from purser.core import csv_import as core_csv
from purser.core import import_overrides as core_overrides
from purser.core import ledger as core
from purser.core import qif as core_qif
from purser.core.nearest import NearestByDay
from purser.core.numkey import number_key
from purser.db import id_in
from purser.ledger import AccountClosedError, LedgerError, NotFoundError
from purser.models import Account, ApiToken, LtreeType, Posting, RawFetch, Transaction

# Where opening balances were booked before issue #860: a category, so each
# account's opening balance counted as income in its first year. They now
# post against ``equity.opening_balances`` (``ledger.OPENING_PATH``), the
# system account the starting balance from the bank uses; rows already on this
# category are moved by ``purser admin move-opening-balances``.
LEGACY_OPENING_BALANCE_CATEGORY = "income.opening_balances"

# The two supported manual-import formats share this planner; only the parse
# step differs. The fallback description is the placeholder shown for a row with
# no payee/memo, and the audit action is ``{fmt}.import`` (issue #138).
#
# ``quicken`` is a Quicken for Mac data file (issue #810, decision 168), read
# by ``core.quicken_mac`` and handed in already parsed. Its fallback is CSV's
# on purpose: the description is part of a row's content hash, and a row from
# the data file must hash exactly as the same row in Quicken for Mac's CSV
# export, the only text export that program has.
_FALLBACK_DESCRIPTION = {"qif": "QIF import", "csv": "CSV import", "quicken": "CSV import"}


def _parse_content(
    content: str,
    *,
    fmt: str,
    date_format: str,
    column_map: dict[str, str] | None,
    parsed: core_qif.QifFile | None = None,
    skip: frozenset[str] = frozenset(),
) -> core_qif.QifFile:
    """Dispatch to the QIF or CSV parser — both emit ``core.qif`` dataclasses.
    A caller that read the file itself (``quicken``) passes it as ``parsed``.
    A file of more than ``PURSER_IMPORT_MAX_ROWS`` lines (a row is one, a
    split row one per split line) is refused (#970): the QIF and CSV
    parsers stop at the first line past it; a file read beforehand is
    counted over the accounts the request imports (not ``skip``)."""
    limit = get_settings().import_max_rows or None
    if parsed is not None:
        if fmt not in _FALLBACK_DESCRIPTION:
            raise LedgerError(f"unknown import format {fmt!r}")
        if limit is not None:
            lines = sum(
                max(1, len(t.splits))
                for name, rows in parsed.transactions.items()
                if name not in skip
                for t in rows
            )
            if lines > limit:
                raise LedgerError(_too_many_lines(limit, fmt))
        try:
            _count_names(parsed)
        except core_qif.TooManyNames as exc:
            raise LedgerError(_too_many_names(exc)) from exc
        return parsed
    names = {
        "max_accounts": core_qif.MAX_FILE_ACCOUNTS,
        "max_categories": core_qif.MAX_FILE_CATEGORIES,
    }
    try:
        if fmt == "csv":
            return core_csv.parse_csv(
                content, date_format=date_format, column_map=column_map, max_lines=limit, **names
            )
        if fmt == "qif":
            return core_qif.parse(content, date_format=date_format, max_lines=limit, **names)
    except core_qif.TooManyLines as exc:
        raise LedgerError(_too_many_lines(exc.max_lines, fmt)) from exc
    except core_qif.TooManyNames as exc:
        raise LedgerError(_too_many_names(exc)) from exc
    raise LedgerError(f"unknown import format {fmt!r}")


def _count_names(parsed: core_qif.QifFile) -> None:
    """The accounts, categories and tags a file read beforehand names (#975), as
    the parsers count them while they read."""
    accounts = core_qif.NameCounter("accounts", core_qif.MAX_FILE_ACCOUNTS)
    categories = core_qif.NameCounter("categories", core_qif.MAX_FILE_CATEGORIES)
    tags = core_qif.NameCounter("tags", core_qif.MAX_FILE_CATEGORIES)
    for name, _type in parsed.accounts:
        accounts.add(name)
    for name, rows in parsed.transactions.items():
        accounts.add(name)
        for t in rows:
            accounts.add(t.transfer_account)
            categories.add(t.category)
            for tag in t.tags:
                tags.add(tag)
            for line in t.splits:
                accounts.add(line.transfer_account)
                categories.add(line.category)
                for tag in line.tags:
                    tags.add(tag)


def _too_many_names(exc: core_qif.TooManyNames) -> str:
    how = {
        "accounts": " (in !Account blocks, an account column, or as [Account] transfer targets)",
        "tags": " (a QIF class, as in Food/Trip, is a tag)",
    }.get(exc.what, "")
    return (
        f"this file names more than {exc.limit:,} {exc.what}{how}; one import takes at "
        f"most {exc.limit:,}. Real files name far fewer: check that this is the export you "
        "meant, or import it in parts"
    )


def check_file_accounts(count: int) -> None:
    """Refuse a file read beforehand (a Quicken data file) that names more
    accounts than one import takes (#975), before any per-account work."""
    if count > core_qif.MAX_FILE_ACCOUNTS:
        raise LedgerError(
            _too_many_names(core_qif.TooManyNames("accounts", core_qif.MAX_FILE_ACCOUNTS))
        )


def check_request_accounts(
    account_map: Mapping[str, Any] | None,
    account_options: Mapping[str, Any] | None = None,
    *,
    category_map: Mapping[str, Any] | None = None,
) -> None:
    """Refuse an ``account_map`` or ``account_options`` with more entries
    than a file may name accounts (#975), or a ``category_map`` with more
    entries than a file may name categories (#1006): each entry costs a
    lookup, and a file never needs more. Every import route and the CLI
    check the request's maps here, before any of that work."""
    for where, entries, limit, what in (
        ("account_map", account_map, core_qif.MAX_FILE_ACCOUNTS, "accounts"),
        ("account_options", account_options, core_qif.MAX_FILE_ACCOUNTS, "accounts"),
        ("category_map", category_map, core_qif.MAX_FILE_CATEGORIES, "categories"),
    ):
        if entries is not None and len(entries) > limit:
            raise LedgerError(
                f"{where} has {len(entries):,} entries; one import takes at most {limit:,}, "
                f"as many as a file may name {what}"
            )


def _too_many_lines(limit: int, fmt: str) -> str:
    what = "rows" if fmt == "csv" else "rows and split lines (a split row counts each line)"
    if fmt == "quicken":
        parts = (
            "leave some of its accounts out (null in account_map) and import them in a later "
            "request"
        )
    else:
        parts = "export some of the accounts, or a range of years, at a time"
    return (
        f"this file has more than {limit:,} {what}, and one import takes at most {limit:,} "
        f"(PURSER_IMPORT_MAX_ROWS on the server). Import it in parts: {parts}; an import "
        "that repeats rows an earlier one brought in skips them"
    )


# QIF carries transaction dates; SimpleFIN posted dates run 1-3 business days
# later, so the suggested cutoff backs off the feed's earliest date by a margin.
DEFAULT_CUTOFF_MARGIN = timedelta(days=3)
# A Quicken data file's downloaded rows carry the bank's own date, the date
# the feed gives the same row, so its suggested cutoff is the feed's first
# day itself (issue #853): a margin there only dropped rows that no feed will
# deliver.
_CUTOFF_MARGIN = {"quicken": timedelta(0)}


def cutoff_margin(fmt: str) -> timedelta:
    """How far before an account's first feed row the suggested cutoff sits."""
    return _CUTOFF_MARGIN.get(fmt, DEFAULT_CUTOFF_MARGIN)


# Sign convention is "suspect" (likely needs inverting) only for accounts whose
# everyday activity is expenses-negative in a normal file: cards and loans.
SUSPECT_TYPES = frozenset({"credit_card", "loan"})

_HASH_CHUNK = 500
# Rows one import writes from which it refreshes the planner's statistics
# before the auto-link pass (see ``import_qif``).
_ANALYZE_AFTER = 1000


# ---------------------------------------------------------------------------
# Per-account options
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QifAccountOptions:
    """Per-file-account import knobs. ``cutoff`` = import only rows strictly
    older than this date (None = import everything). ``invert`` = flip every
    amount at consumption time. ``left_out_category`` (issue #856) is for a
    file account the request leaves out: the category path the one-leg rows
    of transfers into it take on the imported side, instead of the
    uncategorized placeholder. It never changes a row's identity."""

    cutoff: date_type | None = None
    invert: bool = False
    left_out_category: str | None = None


_DEFAULT_OPTIONS = QifAccountOptions()


@dataclass(frozen=True)
class UnclearedRule:
    """What a request does with rows the file marks uncleared that are dated
    before ``before`` (issue #810). ``post``: they land posted, as the
    source's own register counts them. ``leave_out``: they are not imported.
    Without a rule every uncleared row lands ``expected`` (decision 60),
    however old: right for an uncashed check from last week, and hundreds of
    forecast items for the never-cleared rows of a ten-year file."""

    before: date_type
    action: str  # "post" | "leave_out"

    def applies(self, when: date_type) -> bool:
        return when < self.before


UNCLEARED_ACTIONS = ("post", "leave_out")


@dataclass(frozen=True)
class UnclearedRules:
    """Uncleared rules per file account (issue #850): ``by_account`` names an
    account's own rule, or None for no rule (its uncleared rows land
    ``expected`` whatever the default says); every other account takes
    ``default``. A transfer is decided as one: it posts when the rule of any
    of its legs' accounts posts it, and is left out only when every leg's
    rule leaves it out."""

    default: UnclearedRule | None = None
    by_account: dict[str, UnclearedRule | None] = field(default_factory=dict)

    def for_account(self, name: str) -> UnclearedRule | None:
        return self.by_account.get(name, self.default)


def _uncleared_rules(rule: "UnclearedRule | UnclearedRules | None") -> UnclearedRules:
    """One request-wide rule, rules per account, or none, as rules per account."""
    if isinstance(rule, UnclearedRules):
        return rule
    return UnclearedRules(default=rule)


@dataclass(frozen=True)
class NewAccount:
    """A Purser account the commit creates for a file account before it
    imports its rows (issue #810): the import of a whole Quicken file maps
    accounts Purser does not have yet, closed ones among them."""

    name: str
    type: str
    path: str | None = None
    currency: str = "USD"


def _archive_upload(session: Session, content: str, *, source: str) -> RawFetch | None:
    """Archive the verbatim uploaded file to ``raw_fetches`` BEFORE any
    ledger write (raw-first, DESIGN §7 / #127, decision 53).

    The ledger rows this import creates keep ``source_fetch_id`` NULL. That
    NULL is doubly load-bearing — PR-7's cutoff queries AND the #175 review
    scope (``purser/review.py``) both read a non-NULL ``source_fetch_id`` as
    "this row came from the feed" — so the archive link is content hash +
    audit trail, never a foreign key from transactions.

    Re-running the same file is a no-op here too (idempotency mirror of the
    ledger's content-hash dedup): an identical prior archive row short-
    circuits, returning ``None``.
    """
    content_hash = hashlib.sha256(content.encode()).hexdigest()
    existing = session.execute(
        select(RawFetch.id).where(RawFetch.content_hash == content_hash, RawFetch.source == source)
    ).first()
    if existing is not None:
        return None
    raw = RawFetch(
        connection_id=None,
        source=source,
        content_hash=content_hash,
        payload_enc=crypto.encrypt(content),
    )
    session.add(raw)
    session.flush()
    return raw


def _options_for(options: dict[str, QifAccountOptions], qif_name: str) -> QifAccountOptions:
    """Options for a file account: exact key, then the ``__default__`` fallback,
    then the no-op default. (``__default__`` is also the parser's name for a
    single-account file, so an exact hit handles that case too.)"""
    if qif_name in options:
        return options[qif_name]
    if core_qif.DEFAULT_ACCOUNT in options:
        return options[core_qif.DEFAULT_ACCOUNT]
    return _DEFAULT_OPTIONS


def _effective_amount(amount: Decimal, opts: QifAccountOptions) -> Decimal:
    return -amount if opts.invert else amount


def _is_older(when: date_type, cutoff: date_type | None) -> bool:
    """Strictly older than the cutoff imports; a missing cutoff imports all."""
    return cutoff is None or when < cutoff


# ---------------------------------------------------------------------------
# Hashing (dedup identity, DESIGN §7)
# ---------------------------------------------------------------------------


def _description_of(payee: str | None, memo: str | None, fallback: str = "QIF import") -> str:
    return " / ".join(filter(None, [payee, memo])) or fallback


# The pure sha256 recipes (core.content_hash + the abs()-based transfer hash)
# stay intact; keyed_hash composes them into the dictionary-attack-hardened
# form stored in transactions.content_hash (#137, decision 36). Dedup identity
# is unchanged: the same file re-imported dedups exactly, because the migration
# rehashed every existing stored value with the same key.
#
# ``occurrence`` numbers identical rows within one file (#275, decision 68):
# occurrence 1 is the identity every row had before the ordinal existed, the
# n-th identical row adds ``#n`` (core.occurrence_part). _collect assigns them.
def _flat_hash(
    qif_name: str, when: date_type, amount: Decimal, description: str, occurrence: int = 1
) -> str:
    return _normalized_flat_hash(
        qif_name, when, amount, core.normalize_payee(description), occurrence
    )


def _normalized_flat_hash(
    qif_name: str, when: date_type, amount: Decimal, normalized: str, occurrence: int = 1
) -> str:
    """:func:`_flat_hash` of a description already normalized (#1088)."""
    return crypto.keyed_hash(
        core.normalized_content_hash(
            external_account_id=f"qif:{qif_name}",
            date=when,
            amount=amount,
            normalized=normalized,
            occurrence=occurrence,
        )
    )


def _opening_hash(qif_name: str, when: date_type, amount: Decimal, occurrence: int = 1) -> str:
    return crypto.keyed_hash(
        core.content_hash(
            external_account_id=f"qif:{qif_name}",
            date=when,
            amount=amount,
            description="opening balance",
            occurrence=occurrence,
        )
    )


def _transfer_amount_text(amount: Decimal) -> str:
    """A transfer's amount as its identity holds it (#837): the typed value
    in one written form, however the file writes it (``500``, ``500.0`` and
    ``500.00`` are ``500.00``): to the cent when it has two decimals or
    fewer, with all its digits otherwise. Built from the digits, so exact
    for any amount (no context rounding). An amount written to the cent
    hashes exactly as before #837."""
    _sign, digits, exponent = amount.as_tuple()  # abs() would round past 28 digits
    assert isinstance(exponent, int)  # a parsed amount is finite
    if not any(digits):
        return "0.00"
    while exponent < -2 and digits[-1] == 0:
        digits, exponent = digits[:-1], exponent + 1
    if exponent > -2:  # to the cent: pad with zeros
        digits, exponent = digits + (0,) * (exponent + 2), -2
    text = "".join(map(str, digits)).rjust(1 - exponent, "0")
    whole, fraction = text[:exponent], text[exponent:]
    return f"{whole.lstrip('0') or '0'}.{fraction}"


def _transfer_hash(
    account_a: str, account_b: str, date_iso: str, amount: Decimal, occurrence: int = 1
) -> str:
    key = "|".join(
        [
            "qif-transfer",
            *sorted([account_a, account_b]),
            date_iso,
            _transfer_amount_text(amount),
            *core.occurrence_part(occurrence),
        ]
    )
    return crypto.keyed_hash(hashlib.sha256(key.encode()).hexdigest())


# ---------------------------------------------------------------------------
# Planning (pure, read-only) — shared by preview and commit
# ---------------------------------------------------------------------------


@dataclass
class _Counts:
    """Per-file-account disposition. Every file row lands in exactly one of the
    buckets (``in_file`` is their sum); ``uncleared`` is not a bucket but the
    subset of the created rows (flat, transfer legs, one-leg) that land
    ``expected`` because the file marks them uncleared. ``promoted`` is a
    bucket: a row whose identity already exists as an ``expected`` file row
    the file now marks cleared, which posts that row instead of creating one
    (decision 60, #310) — counted per leg for a transfer, like ``transfers``.

    ``split_transfers`` and ``split_remainders`` are not buckets either
    (decision 87): the transfer lines carved out of split rows, and the split
    rows whose lines did not add up to the row's amount (the difference went
    to the uncategorized placeholder). The split row itself lands in one
    bucket, decided by its category part."""

    in_file: int = 0
    would_import: int = 0
    skipped_dedup: int = 0
    skipped_cutoff: int = 0
    skipped_unmapped: int = 0
    skipped_zero_amount: int = 0
    skipped_scheduled: int = 0
    skipped_investment: int = 0
    transfers: int = 0
    opening_balances: int = 0
    one_leg_transfers: int = 0
    promoted: int = 0
    uncleared: int = 0
    split_transfers: int = 0
    split_remainders: int = 0
    # An UnclearedRule's doing: rows left out (a bucket) and rows that landed
    # posted instead of expected (a sub-count of the created buckets).
    skipped_old_uncleared: int = 0
    old_uncleared_posted: int = 0
    # A later import completing a transfer an earlier one booked one-legged
    # because the other side's account was left out then (#849): the leg
    # whose one-leg row exists (a bucket; the row becomes this leg of the
    # transfer) — the other side's leg counts ``transfers``. And, a sub-count
    # of ``skipped_dedup``: legs of this account's transfers whose other side
    # sits as a one-leg row that cannot be completed (it is expected, matched
    # or on a closed account), so this account's side is not booked.
    completed_transfers: int = 0
    transfers_left_one_leg: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "in_file": self.in_file,
            "would_import": self.would_import,
            "skipped_dedup": self.skipped_dedup,
            "skipped_cutoff": self.skipped_cutoff,
            "skipped_unmapped": self.skipped_unmapped,
            "skipped_zero_amount": self.skipped_zero_amount,
            "skipped_scheduled": self.skipped_scheduled,
            "skipped_investment": self.skipped_investment,
            "transfers": self.transfers,
            "opening_balances": self.opening_balances,
            "one_leg_transfers": self.one_leg_transfers,
            "promoted": self.promoted,
            "uncleared": self.uncleared,
            "split_transfers": self.split_transfers,
            "split_remainders": self.split_remainders,
            "skipped_old_uncleared": self.skipped_old_uncleared,
            "old_uncleared_posted": self.old_uncleared_posted,
            "completed_transfers": self.completed_transfers,
            "transfers_left_one_leg": self.transfers_left_one_leg,
        }


def _status_for(cleared: bool) -> core.Status:
    """Cleared rows are bank history (posted); an uncleared row is a forecast
    item the matcher settles against the posted bank row (decision 60)."""
    return core.Status.POSTED if cleared else core.Status.EXPECTED


@dataclass
class _SplitLineItem:
    """One category line of a split row (decision 87), in the real account's
    delta sign. ``category`` None = the uncategorized placeholder."""

    category: str | None
    amount: Decimal
    memo: str | None
    tags: tuple[str, ...] = ()


@dataclass
class _RowItem:
    """A non-transfer file row (flat), a split row's category part (split),
    or a self-transfer (opening balance)."""

    qif_name: str
    kind: str  # "flat" | "split" | "opening"
    amount: Decimal
    date: date_type
    payee: str | None
    description: str
    qif_category: str | None
    content_hash: str
    cutoff_ok: bool
    cleared: bool  # effective: the row's mark, or True in an unmarked account
    cleared_mark: bool  # the row's own mark: only this promotes (decision 60)
    # A flat row from a split's single blank line: the placeholder category,
    # never payee memory (decision 87).
    placeholder: bool = False
    lines: list[_SplitLineItem] = field(default_factory=list)  # kind "split"
    # An opening balance's other identity (decision 168): QIF spells one as a
    # transfer to the row's own account, hashed without payee or memo; a data
    # file and a CSV carry it as the register row it is. The same opening
    # balance imported from either form dedups against the other by this, not
    # by its payee happening to read "Opening Balance".
    alias_hash: str | None = None
    tags: tuple[str, ...] = ()  # a split's are on its lines


@dataclass
class _Leg:
    """One side of a real transfer as it appears in the file."""

    qif_name: str
    other_name: str
    amount: Decimal
    date: date_type
    # The date the two-leg transfer is booked on: the leg's own date, or the
    # other side's when the source links the sides and that one is earlier
    # (decision 168). The one-leg form keeps ``date``.
    booked: date_type
    description: str
    has_description: bool
    flat_hash: str
    self_older: bool
    other_older: bool
    cleared: bool  # effective, as for _RowItem
    cleared_mark: bool  # the leg's own mark, as for _RowItem
    # A transfer line carved out of a split row (decision 87): classified like
    # any leg, but counted as its row's ``split_transfers``, never in a bucket.
    carved: bool = False
    # What ``flat_hash`` is the hash of, beside account, date and amount, in
    # normalized form: the description, or for a carved line its own key
    # ``split:<other>:<description>``. Kept as a short prefix (``split
    # <other>``, empty for an uncarved leg) and the row's normalized
    # description, which every line of a split row shares (#1088): one copy
    # per row, however many lines it has.
    flat_prefix: str = ""
    flat_text: str = ""
    # For a transfer line of a split row: the flat hash of the WHOLE row, the
    # identity it has when it is imported without its lines (a CSV export
    # writes a split as one row). When the ledger already holds that row, the
    # line's money is inside it, so the line is never booked again
    # (decision 168).
    row_hash: str | None = None
    # A row or split line the file left unlinked that a request's override
    # sends to an account (``category: "[Account]"``, issue #855): the
    # override's position and the file category the line had.
    override: int | None = None
    file_category: str | None = None
    # Such a line's payee: what the preview's near misses of the overrides
    # (issue #892) are counted over.
    payee: str | None = None
    tags: tuple[str, ...] = ()
    # The label is a transfer with a class, ``[Savings]/Trip``. Purser read one
    # as a category before it read tags, so the ledger may hold each side of
    # this transfer as an ordinary row (``_classify_group``).
    classed: bool = False

    def flat_hash_at(self, occurrence: int = 1) -> str:
        """The leg's one-leg identity, the ``occurrence``-th of its kind:
        ``_flat_hash`` over its key, built from the shared parts. Normalizing
        ``split:<other>:<description>`` gives the two parts joined by a space
        (the colon is not kept), so the hashed text is unchanged."""
        key = (
            f"{self.flat_prefix} {self.flat_text}"
            if self.flat_prefix and self.flat_text
            else (self.flat_prefix or self.flat_text)
        )
        return _normalized_flat_hash(self.qif_name, self.date, self.amount, key, occurrence)


@dataclass
class _PendingLeg:
    """A transfer leg as the file gives it, before repeats are numbered."""

    leg: _Leg  # hashes still unnumbered: flat_hash holds the first flat hash
    first_transfer: str
    date_iso: str
    # (date in the alphabetically first account, date in the other): the same
    # value on both sides of one transfer, whichever side is read.
    pair_key: tuple[date_type, date_type]
    # The source gave the other side's date (decision 168): the file names
    # this leg's counterpart, so it is never paired by date (issue #893).
    peer: bool = False


# One side of a transfer: (the other side's file account, this side's date and
# amount).
_Side = tuple[str, date_type, Decimal]


@dataclass
class _TransferGroup:
    transfer_hash: str
    legs: list[_Leg] = field(default_factory=list)


@dataclass
class _Collected:
    account_names: list[str]
    row_items: list[_RowItem]
    groups: list[_TransferGroup]
    all_hashes: set[str]
    # File accounts explicitly skipped (mapping value null): name -> row count.
    # Their rows never reach classification but are counted skipped_unmapped so
    # preview and commit agree on where every file row went (issue #138).
    skipped_counts: dict[str, int] = field(default_factory=dict)
    # Zero-amount rows per file account: the ledger rejects zero postings, so
    # they are non-importable regardless of cutoff/dedup and are filtered before
    # hashing/grouping — commit can never trip over them (issue #144).
    zero_counts: dict[str, int] = field(default_factory=dict)
    # Quicken reminder rows per file account (issue #249): upcoming scheduled
    # entries, not history — filtered before hashing so they never land, never
    # half-form a transfer, and stay out of the dedup identity.
    scheduled_counts: dict[str, int] = field(default_factory=dict)
    # QIF investment-section records per file account (issue #274): filtered
    # first, whether or not the account is mapped — never a bank row.
    investment_counts: dict[str, int] = field(default_factory=dict)
    # Split-row sub-counts per file account (decision 87).
    split_transfer_counts: dict[str, int] = field(default_factory=dict)
    split_remainder_counts: dict[str, int] = field(default_factory=dict)
    # Per file account: (booked date, own date, amount) of each transfer leg
    # that the ledger holds, or this run creates, as a two-leg transfer booked
    # EARLIER than the leg's own date, because the other side carries the
    # earlier date (decision 168). Between the two dates the ledger holds the
    # amount and the file's register does not yet, which the Quicken
    # reconciliation report accounts for. Filled by ``_classify``: a leg that
    # degrades to a one-leg row, or dedups against one, is booked on its own
    # date and is not listed.
    booked_early: dict[str, list[tuple[date_type, date_type, Decimal]]] = field(
        default_factory=dict
    )
    # Per file account: (own date, amount) of each row an UnclearedRule left
    # out. Like ``booked_early`` it is filled by ``_classify``, which is what
    # decides: only the classification knows what the ledger ends up holding.
    left_uncleared: dict[str, list[tuple[date_type, Decimal]]] = field(default_factory=dict)
    # Per file account: (own date, amount) of what this plan adds to the
    # account, row by row of its register: a row, a split row's category
    # part, each transfer leg the file carries for it. What an earlier import
    # left in the same months is compared with it (#851).
    created: dict[str, list[tuple[date_type, Decimal]]] = field(default_factory=dict)
    # Per file account: (content hash, own date, amount) of each one-sided
    # row this plan lands, or finds already landed: ordinary rows and one-leg
    # transfer rows, the rows the auto-link pass may merge or absorb onto
    # another date afterwards (#858).
    one_sided: dict[str, list[tuple[str, date_type, Decimal]]] = field(default_factory=dict)


@dataclass
class _FlatCreate:
    qif_name: str
    amount: Decimal
    date: date_type
    payee: str | None
    description: str
    qif_category: str | None
    content_hash: str
    status: core.Status
    placeholder: bool = False
    # The transfer leg this row is the one-leg form of, or None for an
    # ordinary row: the commit gives it the left-out account's category
    # (issue #856) and the override report counts it (issue #855).
    leg: "_Leg | None" = None
    tags: tuple[str, ...] = ()


@dataclass
class _SplitCreate:
    """One split transaction: a real leg of ``amount`` and a category leg per
    line (decision 87)."""

    qif_name: str
    amount: Decimal
    date: date_type
    payee: str | None
    description: str
    lines: list[_SplitLineItem]
    content_hash: str
    status: core.Status


@dataclass
class _OpeningCreate:
    qif_name: str
    amount: Decimal
    date: date_type
    payee: str | None
    content_hash: str
    tags: tuple[str, ...] = ()


@dataclass
class _TransferCreate:
    from_name: str
    to_name: str
    amount: Decimal  # abs()
    date: date_type
    description: str | None
    content_hash: str
    status: core.Status
    tags: tuple[str, ...] = ()


@dataclass
class _Promote:
    """Post an existing ``expected`` file row the file now marks cleared."""

    content_hash: str


@dataclass
class _Complete:
    """Complete a transfer an earlier import booked as one-leg rows (#849):
    book ``transfer`` and absorb into it each stored one-leg row, named by
    ``(file account, its content hash, its amount)``."""

    transfer: _TransferCreate
    one_legs: list[tuple[str, str, Decimal]]


_Action = _FlatCreate | _SplitCreate | _OpeningCreate | _TransferCreate | _Promote | _Complete


def _collect(
    parsed: core_qif.QifFile,
    options: dict[str, QifAccountOptions],
    *,
    skip: frozenset[str] = frozenset(),
    fallback: str = "QIF import",
    matcher: core_overrides.Matcher | None = None,
) -> _Collected:
    """Turn the parsed file + options into classifiable items and every content
    hash the plan could touch. Pure: applies invert, computes cutoff eligibility
    and hashes, groups transfer legs by their symmetric hash — no DB, no writes.

    ``skip`` names file accounts the caller mapped to null (don't import): their
    own rows are removed here (counted ``skipped_unmapped`` in ``_classify``) and
    a transfer whose counterpart is skipped degrades to a one-leg flat on the
    imported side via the existing split machinery (``other_older`` forced False).
    Investment-section records (issue #274) are filtered first, in skipped
    accounts too, into ``skipped_investment``.

    A row with split lines (decision 87) is decomposed: each transfer line
    ``S[X]`` becomes an ordinary leg to X (carved, so it counts as the row's
    ``split_transfers`` rather than a row of its own), and the category lines,
    plus a placeholder line for whatever the lines leave unexplained, form the
    row's category part: a split row (two or more lines) or a flat row (one),
    of ``T`` minus the transfer lines, hashed like the flat row over ``T``.
    When the transfer lines account for all of ``T`` there is no category part
    and the first transfer line carries the row's bucket instead (category
    lines that net to zero book nothing).

    Cleared status is settled per file account (decision 60): when at least one
    of its rows is marked cleared/reconciled, an unmarked row is uncleared; an
    account with no marks at all carries no clearing information — bank-generated
    exports never mark rows, and Quicken leaves a never-reconciled account (cash)
    unmarked — so every row in it counts as cleared rather than turning its whole
    history into forecast items.

    Identical rows are numbered in file order (#275, decision 68): the n-th
    flat/opening row with one content hash is occurrence n, and the n-th leg a
    file account carries for one transfer identity (counterpart, date, amount)
    joins transfer n — so two identical coffees, or two identical same-day
    transfers, import as two. Every counter follows the order in which
    ``_classify`` claims hashes, so occurrence 1 is always the row that held the
    unqualified hash before the ordinal existed. A leg's flat hash (the identity
    of its one-leg form, and what the two-leg guard checks) is numbered only
    among its file account's legs of the same transfer: across transfers, which
    leg claimed the unqualified hash depended on file layout and on which
    transfers split, so a wider count could renumber a leg whose one-leg row
    already exists.

    ``matcher`` holds the request's overrides. A row the file left without a
    transfer link, or such a line of a split row, whose first matching
    override names an account (``category: "[Account]"``, issue #855) is a
    transfer leg to that file account from here on, exactly as if the file
    had linked it: it pairs with a leg of the same transfer, books both sides
    when the other register holds none, and degrades to a one-leg row when
    that account is left out. Its one-leg identity is the row's own flat
    hash (or, for a split line, its row is found whole), so a row an earlier
    import booked under a category is never booked twice: the transfer is
    completed from it like from a one-leg row (#849, ``_Complete``), or, for
    a split line, the whole-row guard leaves the line in its row.
    """
    if matcher is not None:
        _check_override_work(parsed, skip, matcher)
    row_items: list[_RowItem] = []
    groups: dict[str, _TransferGroup] = {}
    all_hashes: set[str] = set()
    skipped_counts: dict[str, int] = {}
    zero_counts: dict[str, int] = {}
    scheduled_counts: dict[str, int] = {}
    investment_counts: dict[str, int] = {}
    split_transfer_counts: dict[str, int] = {}
    split_remainder_counts: dict[str, int] = {}
    # Occurrence counters for this file (decision 68). Keys are occurrence-1
    # hashes, so "identical" means exactly what the content hash says it means.
    row_occurrence = core.OccurrenceCounter[str]()
    alias_occurrence = core.OccurrenceCounter[str]()  # an opening balance's, as a flat row
    leg_flat_occurrence = core.OccurrenceCounter[tuple[str, str]]()
    pending_legs: list[_PendingLeg] = []

    def sent_to(
        qif_name: str, t: core_qif.QifTransaction, amount: Decimal, file_category: str | None
    ) -> tuple[str, int] | None:
        """(file account, override position) when the first override matching
        this unlinked line names an account (issue #855), else None."""
        if matcher is None:
            return None
        override = matcher.decide(
            file_account=qif_name,
            payee=t.payee,
            amount=amount,
            date=t.date,
            file_category=file_category,
        )
        target = None if override is None else account_target(override.category)
        if override is None or target is None or target == qif_name:
            return None
        return target, override.index

    def add_row(
        qif_name: str,
        opts: QifAccountOptions,
        t: core_qif.QifTransaction,
        *,
        cleared: bool,
        hash_amount: Decimal,
        amount: Decimal,
        description: str,
        kind: str,
        qif_category: str | None = None,
        placeholder: bool = False,
        lines: list[_SplitLineItem] | None = None,
        normalized: str | None = None,
        tags: tuple[str, ...] = (),
    ) -> str:
        """A flat row, or a split row's category part: identified by the flat
        hash over the file's ``T`` (``hash_amount``) whatever amount it books.
        Returns that hash. ``normalized`` is ``description`` already
        normalized, when the caller has it."""
        if normalized is None:
            normalized = core.normalize_payee(description)
        content_hash = _normalized_flat_hash(qif_name, t.date, hash_amount, normalized)
        occurrence = row_occurrence(content_hash)
        if occurrence > 1:
            content_hash = _normalized_flat_hash(
                qif_name, t.date, hash_amount, normalized, occurrence
            )
        all_hashes.add(content_hash)
        row_items.append(
            _RowItem(
                qif_name=qif_name,
                kind=kind,
                amount=amount,
                date=t.date,
                payee=t.payee,
                description=description,
                qif_category=qif_category,
                content_hash=content_hash,
                cutoff_ok=_is_older(t.date, opts.cutoff),
                cleared=cleared,
                cleared_mark=t.cleared,
                placeholder=placeholder,
                lines=lines or [],
                tags=tags,
            )
        )
        return content_hash

    def add_leg(
        qif_name: str,
        opts: QifAccountOptions,
        t: core_qif.QifTransaction,
        *,
        cleared: bool,
        other: str,
        amount: Decimal,
        carved: bool,
        peer_date: date_type | None,
        row_hash: str | None = None,
        override: int | None = None,
        file_category: str | None = None,
        description: str | None = None,
        normalized: str | None = None,
        tags: tuple[str, ...] = (),
    ) -> None:
        """One transfer leg. A split row passes its ``description`` and its
        ``normalized`` form, built once for the row and shared by every line
        (#1088): a memo is never copied or normalized once per line."""
        other_opts = _options_for(options, other)
        # A source that links the two sides of a transfer gives the other
        # side's date (decision 168). The transfer is identified and booked on
        # the earlier of the two, so both legs reach one transfer hash whatever
        # their own dates, and each side answers to its own cutoff with its own
        # date. Without one (QIF, CSV) the other side is taken to share this
        # row's date, as always.
        other_date = peer_date or t.date
        booked = min(t.date, other_date)
        date_iso = booked.isoformat()
        if description is None:
            description = _description_of(t.payee, t.memo, fallback)
        if normalized is None:
            normalized = core.normalize_payee(description)
        first_transfer = _transfer_hash(qif_name, other, date_iso, amount)
        # A carved split line's one-leg identity has its own key,
        # ``split:<other>:<description>``, so it can never collide with its
        # row's flat hash over T (decision 87).
        flat_prefix = core.normalize_payee(f"split:{other}") if carved else ""
        # A skipped counterpart can never form a 2-leg transfer; treat
        # its side as "inside its cutoff" so this leg degrades to a
        # one-leg flat on the imported side (never links to a row we
        # are not importing).
        other_older = False if other in skip else _is_older(other_date, other_opts.cutoff)
        leg = _Leg(
            qif_name=qif_name,
            other_name=other,
            amount=amount,
            date=t.date,
            booked=booked,
            description=description,
            has_description=bool(t.payee or t.memo),
            flat_hash="",  # set below, from the key's parts
            self_older=_is_older(t.date, opts.cutoff),
            other_older=other_older,
            cleared=cleared,
            cleared_mark=t.cleared,
            carved=carved,
            flat_prefix=flat_prefix,
            flat_text=normalized,
            row_hash=row_hash,
            override=override,
            file_category=file_category,
            payee=t.payee if override is not None else None,
            tags=tags,
            # A source with tags of its own gives the other side's date.
            classed=bool(tags) and override is None and peer_date is None,
        )
        leg.flat_hash = leg.flat_hash_at()
        # Which transfer of several identical ones this leg belongs to is
        # settled after the whole file is read (see below).
        pending_legs.append(
            _PendingLeg(
                leg=leg,
                first_transfer=first_transfer,
                date_iso=date_iso,
                pair_key=(t.date, other_date) if qif_name <= other else (other_date, t.date),
                peer=peer_date is not None,
            )
        )

    def add_split(
        qif_name: str,
        opts: QifAccountOptions,
        t: core_qif.QifTransaction,
        *,
        cleared: bool,
        amount: Decimal,
    ) -> None:
        """Decompose a split row (decision 87, model B)."""
        # (other account, amount, other side's date, override, file category, tags)
        transfer_lines: list[
            tuple[str, Decimal, date_type | None, int | None, str | None, tuple[str, ...]]
        ] = []
        lines: list[_SplitLineItem] = []
        for line in t.splits:
            share = _effective_amount(line.amount, opts)
            if share == 0:
                continue
            if line.transfer_account is not None and line.transfer_account != qif_name:
                transfer_lines.append(
                    (line.transfer_account, share, line.peer_date, None, None, line.tags)
                )
            elif line.transfer_account is None and (
                sent := sent_to(qif_name, t, share, line.category)
            ):
                transfer_lines.append((sent[0], share, None, sent[1], line.category, line.tags))
            else:
                # A blank line (or a "transfer" to the row's own account)
                # goes to the placeholder, never to payee memory.
                lines.append(
                    _SplitLineItem(
                        category=line.category, amount=share, memo=line.memo, tags=line.tags
                    )
                )
        transferred = sum((line[1] for line in transfer_lines), Decimal(0))
        remainder = amount - transferred - sum((line.amount for line in lines), Decimal(0))
        if remainder != 0:
            lines.append(_SplitLineItem(category=None, amount=remainder, memo=None))
            split_remainder_counts[qif_name] = split_remainder_counts.get(qif_name, 0) + 1
        category_total = amount - transferred
        # No category part: the first transfer line carries the row's bucket.
        carrier = category_total == 0
        # Built and normalized once for the row; every line shares them (#1088).
        description = _description_of(t.payee, t.memo, fallback)
        normalized = core.normalize_payee(description)
        if carrier:
            # No row of its own is hashed, so no occurrence is consumed: the
            # whole row's identity is only looked up (see _Leg.row_hash).
            row_hash = _normalized_flat_hash(qif_name, t.date, amount, normalized)
            all_hashes.add(row_hash)
        elif len(lines) == 1:
            row_hash = add_row(
                qif_name,
                opts,
                t,
                cleared=cleared,
                hash_amount=amount,
                amount=category_total,
                description=description,
                kind="flat",
                qif_category=lines[0].category,
                placeholder=lines[0].category is None,
                normalized=normalized,
                tags=lines[0].tags,
            )
        else:
            row_hash = add_row(
                qif_name,
                opts,
                t,
                cleared=cleared,
                hash_amount=amount,
                amount=category_total,
                description=description,
                kind="split",
                lines=lines,
                normalized=normalized,
            )
        for i, (other, share, peer_date, override, file_category, tags) in enumerate(
            transfer_lines
        ):
            carved = not (carrier and i == 0)
            add_leg(
                qif_name,
                opts,
                t,
                cleared=cleared,
                other=other,
                amount=share,
                carved=carved,
                peer_date=peer_date,
                row_hash=row_hash,
                override=override,
                file_category=file_category,
                description=description,
                normalized=normalized,
                tags=tags,
            )
            if carved:
                split_transfer_counts[qif_name] = split_transfer_counts.get(qif_name, 0) + 1

    for qif_name, all_txns in parsed.transactions.items():
        # Investment actions are never bank rows (issue #274): out before the
        # skip, the reminders and the cleared-mark rule.
        txns = [t for t in all_txns if not t.investment]
        if len(txns) < len(all_txns):
            investment_counts[qif_name] = len(all_txns) - len(txns)
        if qif_name in skip:
            skipped_counts[qif_name] = len(txns)
            continue
        opts = _options_for(options, qif_name)
        marked = any(t.cleared for t in txns)
        for t in txns:
            if t.scheduled:
                # A reminder, not history: never hashed, never imported.
                scheduled_counts[qif_name] = scheduled_counts.get(qif_name, 0) + 1
                continue
            cleared = t.cleared or not marked
            amount = _effective_amount(t.amount, opts)
            if amount == 0 and not moves_money_at_zero(t, qif_name):
                # Quicken exports carry $0 marker rows ("Live Opening Balance"
                # etc.); a zero posting is a LedgerError, so bucket them here —
                # a zero transfer leg must also never half-form a pair.
                #
                # Not a split row that nets to zero around transfer lines
                # (money in from one account and out to another, or a deposit
                # passed straight on): its lines move money, and the other
                # accounts' rows pair with them. Skipping it left each of those
                # to book a transfer alone, against this account (#810).
                zero_counts[qif_name] = zero_counts.get(qif_name, 0) + 1
                continue
            if t.opening:
                # An opening balance the source names as one (a Quicken data
                # file, decision 168): booked like the self-transfer below,
                # but identified as the ordinary row it is in the register,
                # which is how a CSV export of the same file carries it.
                description = _description_of(t.payee, t.memo, fallback)
                content_hash = _flat_hash(qif_name, t.date, amount, description)
                occurrence = row_occurrence(content_hash)
                if occurrence > 1:
                    content_hash = _flat_hash(qif_name, t.date, amount, description, occurrence)
                # The identity QIF gives the same opening balance.
                alias = _opening_hash(qif_name, t.date, amount, occurrence)
                all_hashes.update((content_hash, alias))
                row_items.append(
                    _RowItem(
                        qif_name=qif_name,
                        kind="opening",
                        amount=amount,
                        date=t.date,
                        payee=t.payee,
                        description="opening balance",
                        qif_category=None,
                        content_hash=content_hash,
                        cutoff_ok=_is_older(t.date, opts.cutoff),
                        cleared=cleared,
                        cleared_mark=t.cleared,
                        alias_hash=None if alias == content_hash else alias,
                        tags=t.tags,
                    )
                )
            elif t.splits:
                add_split(qif_name, opts, t, cleared=cleared, amount=amount)
            elif t.transfer_account is None and (sent := sent_to(qif_name, t, amount, t.category)):
                add_leg(
                    qif_name,
                    opts,
                    t,
                    cleared=cleared,
                    other=sent[0],
                    amount=amount,
                    carved=False,
                    peer_date=None,
                    override=sent[1],
                    file_category=t.category,
                    tags=t.tags,
                )
            elif t.transfer_account is None:
                description = _description_of(t.payee, t.memo, fallback)
                add_row(
                    qif_name,
                    opts,
                    t,
                    cleared=cleared,
                    hash_amount=amount,
                    amount=amount,
                    description=description,
                    kind="flat",
                    qif_category=t.category,
                    tags=t.tags,
                )
            elif t.transfer_account == qif_name:
                # Self-transfer = Quicken's opening balance convention. It
                # shares the flat rows' hash space, so it shares their counter.
                content_hash = _opening_hash(qif_name, t.date, amount)
                occurrence = row_occurrence(content_hash)
                if occurrence > 1:
                    content_hash = _opening_hash(qif_name, t.date, amount, occurrence)
                # The identity a source that names opening balances gives
                # this row: the register row it is, payee and memo included, and
                # numbered as one, among those alike in payee too.
                described = _description_of(t.payee, t.memo, fallback)
                alias = _flat_hash(qif_name, t.date, amount, described)
                if (nth := alias_occurrence(alias)) > 1:
                    alias = _flat_hash(qif_name, t.date, amount, described, nth)
                all_hashes.update((content_hash, alias))
                row_items.append(
                    _RowItem(
                        qif_name=qif_name,
                        kind="opening",
                        amount=amount,
                        date=t.date,
                        payee=t.payee,
                        description="opening balance",
                        qif_category=None,
                        content_hash=content_hash,
                        cutoff_ok=_is_older(t.date, opts.cutoff),
                        cleared=cleared,
                        cleared_mark=t.cleared,
                        alias_hash=None if alias == content_hash else alias,
                        tags=t.tags,
                    )
                )
            else:
                add_leg(
                    qif_name,
                    opts,
                    t,
                    cleared=cleared,
                    other=t.transfer_account,
                    amount=amount,
                    carved=False,
                    peer_date=t.peer_date,
                    tags=t.tags,
                )

    # An [Account] entry's legs whose other side is dated a few days away
    # join it (issue #893), before the repeats are numbered.
    if matcher is not None:
        _pair_across_days(pending_legs, options, skip, matcher)
    # Then two sides the file links that two registers date apart (#837).
    _pair_linked_across_days(pending_legs, options, skip)

    # Number the repeats of one transfer identity (decision 68): the k-th leg
    # a file account carries for it joins transfer k, with the counterpart's
    # k-th leg. "k-th" is file order — and, when the source says which date
    # the other side carries (decision 168), legs are first put in the order
    # of both sides' dates, which is the same order in both registers. Without
    # that, two equal transfers on one day whose other sides are dated apart
    # were numbered by each register's own date order: each leg joined the
    # wrong twin, and under a cutoff between the two dates one side was
    # booked twice. QIF and CSV legs of one identity all share one date, so
    # for them this is file order exactly as before.
    by_identity: dict[tuple[str, str], list[_PendingLeg]] = {}
    for entry in pending_legs:
        by_identity.setdefault((entry.leg.qif_name, entry.first_transfer), []).append(entry)
    transfer_hash_of: dict[int, str] = {}
    for entries in by_identity.values():
        for occurrence, entry in enumerate(sorted(entries, key=lambda e: e.pair_key), start=1):
            leg = entry.leg
            transfer_hash_of[id(entry)] = (
                entry.first_transfer
                if occurrence == 1
                else _transfer_hash(
                    leg.qif_name, leg.other_name, entry.date_iso, leg.amount, occurrence
                )
            )
            flat_occurrence = leg_flat_occurrence((entry.first_transfer, leg.flat_hash))
            if flat_occurrence > 1:
                leg.flat_hash = leg.flat_hash_at(flat_occurrence)
    for entry in pending_legs:  # groups in file order, as always
        transfer_hash = transfer_hash_of[id(entry)]
        all_hashes.add(transfer_hash)
        all_hashes.add(entry.leg.flat_hash)
        groups.setdefault(transfer_hash, _TransferGroup(transfer_hash=transfer_hash)).legs.append(
            entry.leg
        )

    # One-leg forms that share a flat hash across different transfers (two
    # identical moves on one day to two different accounts): the second and
    # later take the next occurrence when both degrade (see _one_leg_hash), so
    # those identities are looked up too.
    twins: dict[str, list[_Leg]] = {}
    for group in groups.values():
        for leg in group.legs:
            twins.setdefault(leg.flat_hash, []).append(leg)
    for sharing in twins.values():
        for occurrence, leg in enumerate(sharing[1:], start=2):
            all_hashes.add(leg.flat_hash_at(occurrence))

    return _Collected(
        account_names=list(parsed.transactions.keys()),
        row_items=row_items,
        groups=list(groups.values()),
        all_hashes=all_hashes,
        skipped_counts=skipped_counts,
        zero_counts=zero_counts,
        scheduled_counts=scheduled_counts,
        investment_counts=investment_counts,
        split_transfer_counts=split_transfer_counts,
        split_remainder_counts=split_remainder_counts,
    )


def _check_override_work(
    parsed: core_qif.QifFile, skip: frozenset[str], matcher: core_overrides.Matcher
) -> None:
    """Refuse, before any matching, a request whose overrides could cost
    more than ``PURSER_IMPORT_MAX_OVERRIDE_CHECKS`` (line, entry) checks
    (issue #970; 0 checks nothing). Every line of the accounts it imports counts, a split row's
    lines each: the lines an override is asked about, and more."""
    limit = get_settings().import_max_override_checks
    if not limit:
        return
    payees = [
        t.payee
        for name, rows in parsed.transactions.items()
        if name not in skip
        for t in rows
        for _ in range(max(1, len(t.splits)))
    ]
    try:
        core_overrides.check_pairs(
            matcher.pairs(payees, limit),
            lines=len(payees),
            entries=len(matcher.overrides),
            limit=limit,
        )
    except core_overrides.OverrideWorkError as exc:
        raise LedgerError(str(exc)) from exc


def _without_partner(pending: list[_PendingLeg]) -> list[tuple[int, _PendingLeg]]:
    """(position, leg) of the legs no leg of the other account partners under
    the same transfer identity: per identity, the k-th leg of each side (in
    ``pair_key`` order) partners the other side's k-th; the rest are left."""
    by_identity: dict[str, dict[str, list[tuple[int, _PendingLeg]]]] = {}
    for position, entry in enumerate(pending):
        sides = by_identity.setdefault(entry.first_transfer, {})
        sides.setdefault(entry.leg.qif_name, []).append((position, entry))
    loose: list[tuple[int, _PendingLeg]] = []
    for sides in by_identity.values():
        ordered = [sorted(side, key=lambda p: p[1].pair_key) for side in sides.values()]
        paired = min(len(side) for side in ordered) if len(ordered) == 2 else 0
        for side in ordered:
            loose.extend(side[paired:])
    return loose


def _pair_across_days(
    pending: list[_PendingLeg],
    options: dict[str, QifAccountOptions],
    skip: frozenset[str],
    matcher: core_overrides.Matcher,
) -> None:
    """Pair the legs an ``[Account]`` entry made with the other register's
    side of the same transfer dated up to the entry's ``within_days`` away
    (issue #893). In place; pure.

    Two registers date one transfer apart (each bank posts it on its own
    day), and a leg pairs by the symmetric transfer hash, which holds the
    date: left alone, each side booked the whole transfer by itself and the
    money counted twice in both accounts. A leg already paired in the file
    (same transfer identity on the other side, numbered as ``_collect``
    numbers them) keeps its partner; of the rest, a leg an entry made pairs
    with a leg of the other account that carries the opposite amount and
    names this account back: one an entry made there too, or one the file
    links whose other side the file does not give (a linked leg with a
    ``peer_date`` names its own). The window is the entry's, the smaller of
    the two entries' when both sides were sent. Pairs are chosen nearest
    date first, then in file order, and a leg pairs once at most.

    A pair is then one transfer exactly as a source that links the sides
    gives it (decision 168): booked, and identified, on the earlier of the
    two dates, each side answering to its own cutoff with its own date. The
    earlier side keeps the transfer identity it had alone, and each side
    keeps its one-leg identity (its row's own flat hash), so a run before
    this pairing, or one without the entry, dedups against the same rows.
    """
    loose = _without_partner(pending)

    def window(entry: _PendingLeg) -> int | None:
        if entry.leg.override is None:
            return None
        return matcher.overrides[entry.leg.override].window

    # Buckets of legs that could be two sides of one transfer: the same two
    # accounts and the same amount.
    sent = {(e.leg.qif_name, e.leg.other_name) for _, e in loose if e.leg.override is not None}
    # The amount as text (core.numkey, #1006): a file's amounts can be chosen
    # to share one hash, which would make these dicts quadratic.
    buckets: dict[tuple[str, str, str], list[tuple[int, _PendingLeg]]] = {}
    for position, entry in sorted(loose, key=lambda p: p[0]):
        leg = entry.leg
        if entry.peer or leg.other_name in skip or leg.qif_name == leg.other_name:
            continue
        if leg.override is None and (leg.other_name, leg.qif_name) not in sent:
            continue
        low, high = sorted((leg.qif_name, leg.other_name))
        buckets.setdefault((low, high, number_key(abs(leg.amount))), []).append((position, entry))

    # The pairs are the ones a greedy pass over every candidate pair sorted by
    # (days apart, the earlier position, the later one) takes, found without
    # listing the candidates (issue #960: a bucket of N legs on each side
    # held N² of them, from a read-scope preview). Days apart run from 1 to
    # the widest window. For one distance, the candidates sorted by the
    # earlier position are each leg's own, in file order: a leg still free
    # takes the free leg of the other side, at that distance, with the
    # smallest position. That one comes after it in the file, since a free
    # leg before it that could pair with it would already have taken it.
    # The other side's legs are queued per (account, other account, amount,
    # date) in file order, those an entry made apart from those the file
    # links (two linked legs never pair by date), so each leg is looked at a
    # bounded number of times per distance.
    members = sorted(
        ((position, entry, window(entry)) for legs in buckets.values() for position, entry in legs),
        key=lambda m: m[0],
    )
    # No pair is wider than the widest window an entry gives, nor than this.
    reach = min(
        core_overrides.MAX_WITHIN_DAYS,
        max((limit for _, _, limit in members if limit is not None), default=0),
    )
    Member = tuple[int, _PendingLeg, int | None]
    queues: dict[tuple[str, str, str, date_type, bool], deque[Member]] = {}
    for member in members:
        leg = member[1].leg
        key = (leg.qif_name, leg.other_name, number_key(leg.amount), leg.date, member[2] is None)
        queues.setdefault(key, deque()).append(member)
    edges: list[tuple[int, int, int, _PendingLeg, _PendingLeg]] = []
    taken: set[int] = set()
    for gap in range(1, reach + 1):
        apart = timedelta(days=gap)
        # A leg taken, or whose window is narrower than ``gap``, is out for
        # good: distances only grow.
        members = [m for m in members if id(m[1]) not in taken and (m[2] is None or gap <= m[2])]
        for position, entry, limit in members:
            if id(entry) in taken:
                continue
            leg = entry.leg
            best: Member | None = None
            opposite = number_key(-leg.amount)
            for day in _days_around(leg.date, apart):
                for linked in (False, True) if limit is not None else (False,):
                    queue = queues.get((leg.other_name, leg.qif_name, opposite, day, linked))
                    while queue and (
                        id(queue[0][1]) in taken or (queue[0][2] is not None and queue[0][2] < gap)
                    ):
                        queue.popleft()
                    if queue and (best is None or queue[0][0] < best[0]):
                        best = queue[0]
            if best is None:
                continue
            taken.update((id(entry), id(best[1])))
            first, second = sorted((position, best[0]))
            edges.append((gap, first, second, entry, best[1]))
    edges.sort(key=lambda e: (e[0], e[1], e[2]))
    for _gap, _first, _second, x, y in edges:
        booked = min(x.leg.date, y.leg.date)
        for entry, mate in ((x, y), (y, x)):
            leg = entry.leg
            leg.booked = booked
            entry.date_iso = booked.isoformat()
            entry.first_transfer = _transfer_hash(
                leg.qif_name, leg.other_name, entry.date_iso, leg.amount
            )
            entry.pair_key = (
                (leg.date, mate.leg.date)
                if leg.qif_name <= leg.other_name
                else (mate.leg.date, leg.date)
            )
            leg.other_older = _is_older(mate.leg.date, _options_for(options, leg.other_name).cutoff)


def _pair_linked_across_days(
    pending: list[_PendingLeg], options: dict[str, QifAccountOptions], skip: frozenset[str]
) -> None:
    """Pair the two sides of a transfer the file links (``[Account]`` on
    both, no ``peer_date``) that two registers date apart, up to
    :data:`DEFAULT_WITHIN_DAYS` (the household transfer window's default, a
    constant: parsing is pure, decision 195) (#837). In place; pure.

    Runs after :func:`_pair_across_days` over the legs still without a
    partner and not paired there (a leg that pass paired carries two dates
    in ``pair_key``), so a pair an ``[Account]`` entry made is never taken
    from it. Only linked legs pair here. Pairs are chosen as there: nearest date
    first, then file order, each leg once; a pair is booked and identified
    on the earlier date, each side answering to its own cutoff."""
    members = _without_partner(pending)
    members = sorted(
        (
            (position, entry)
            for position, entry in members
            if entry.leg.override is None
            and not entry.peer
            # Not a leg the entries' pass paired: its two dates differ.
            and entry.pair_key[0] == entry.pair_key[1]
            and entry.leg.other_name not in skip
            and entry.leg.qif_name != entry.leg.other_name
        ),
        key=lambda m: m[0],
    )
    # The other side's legs queued per (account, other account, amount,
    # date) in file order (#960: never every candidate pair). For one
    # distance, a free leg in file order takes the free leg at that distance
    # with the smallest position, as _pair_across_days does.
    queues: dict[tuple[str, str, str, date_type], deque[tuple[int, _PendingLeg]]] = {}
    for member in members:
        leg = member[1].leg
        key = (leg.qif_name, leg.other_name, number_key(leg.amount), leg.date)
        queues.setdefault(key, deque()).append(member)
    taken: set[int] = set()
    for gap in range(1, core_overrides.DEFAULT_WITHIN_DAYS + 1):
        apart = timedelta(days=gap)
        members = [m for m in members if id(m[1]) not in taken]
        for _position, entry in members:
            if id(entry) in taken:
                continue
            leg = entry.leg
            best: tuple[int, _PendingLeg] | None = None
            for day in _days_around(leg.date, apart):
                queue = queues.get((leg.other_name, leg.qif_name, number_key(-leg.amount), day))
                while queue and id(queue[0][1]) in taken:
                    queue.popleft()
                if queue and (best is None or queue[0][0] < best[0]):
                    best = queue[0]
            if best is None:
                continue
            taken.update((id(entry), id(best[1])))
            mate = best[1]
            booked = min(leg.date, mate.leg.date)
            for one, other in ((entry, mate), (mate, entry)):
                one.leg.booked = booked
                one.date_iso = booked.isoformat()
                one.first_transfer = _transfer_hash(
                    one.leg.qif_name, one.leg.other_name, one.date_iso, one.leg.amount
                )
                one.pair_key = (
                    (one.leg.date, other.leg.date)
                    if one.leg.qif_name <= one.leg.other_name
                    else (other.leg.date, one.leg.date)
                )
                one.leg.other_older = _is_older(
                    other.leg.date, _options_for(options, one.leg.other_name).cutoff
                )


def _days_around(day: date_type, apart: timedelta) -> list[date_type]:
    """The two dates ``apart`` before and after ``day`` that exist."""
    out = []
    for sign in (-1, 1):
        try:
            out.append(day + sign * apart)
        except OverflowError:
            continue
    return out


def moves_money_at_zero(t: core_qif.QifTransaction, qif_name: str) -> bool:
    """A split row whose lines include a non-zero transfer to another account:
    it moves money even when the row itself nets to zero, so it is decomposed
    like any split instead of being skipped as a zero-amount row."""
    return any(
        line.amount != 0 and line.transfer_account is not None and line.transfer_account != qif_name
        for line in t.splits
    )


@dataclass(frozen=True)
class PlanEffects:
    """What a request does that a balance comparison has to know (the Quicken
    reconciliation report): per file account, the transfer legs the ledger
    holds earlier than their own date, ``(booked, own date, amount)``, and the
    rows an uncleared rule leaves out, ``(own date, amount)``. ``created`` is
    what the plan adds, ``(own date, amount)`` (#851), and ``one_sided`` the
    one-sided rows it lands or finds, ``(content hash, own date, amount)``
    (#858); see :class:`_Collected`."""

    booked_early: dict[str, list[tuple[date_type, date_type, Decimal]]]
    left_uncleared: dict[str, list[tuple[date_type, Decimal]]]
    created: dict[str, list[tuple[date_type, Decimal]]] = field(default_factory=dict)
    one_sided: dict[str, list[tuple[str, date_type, Decimal]]] = field(default_factory=dict)


def plan_effects(
    session: Session,
    parsed: core_qif.QifFile,
    account_options: dict[str, QifAccountOptions] | None,
    *,
    mapped: frozenset[str],
    skip: frozenset[str] = frozenset(),
    fmt: str = "qif",
    uncleared_rule: UnclearedRule | UnclearedRules | None = None,
    account_ids: dict[str, uuid.UUID | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
) -> PlanEffects:
    """Classify a request against the ledger as it is now and report its
    :class:`PlanEffects`. Read-only. Before a commit it describes what the
    commit will book; after it, what the ledger holds: a transfer this request
    created is then found by its hash, a row it left out is still absent.
    ``mapped`` names the file accounts the request maps or creates;
    ``account_ids`` gives the Purser account of each that exists (a
    transfer is completed only from a row on its file account's account);
    ``category_overrides`` matter where one sends rows to an account."""
    skip = skip | _unmapped_investment(parsed, dict.fromkeys(mapped, ""))
    collected = _collect(
        parsed,
        account_options or {},
        skip=skip,
        fallback=_FALLBACK_DESCRIPTION[fmt],
        matcher=_override_matcher(session, category_overrides),
    )
    existing = _existing_hashes(session, collected.all_hashes)
    _classify(
        collected,
        existing,
        _promotable_hashes(session, existing),
        uncleared_rule,
        _stored_one_legs(session, collected, existing, account_ids or {}),
    )
    return PlanEffects(
        booked_early=collected.booked_early,
        left_uncleared=collected.left_uncleared,
        created=collected.created,
        one_sided=collected.one_sided,
    )


def _unmapped_investment(
    parsed: core_qif.QifFile, account_map: dict[str, str] | None
) -> frozenset[str]:
    """Investment accounts the request does not map (issue #274, decision 84):
    left out like a skipped account, so bank legs into one degrade to one-leg
    rows on the bank side instead of requiring a mapping. Preview and commit
    derive it from the same request, so the preview still equals the commit.

    Left out by default because mapping one to a holdings-tracked brokerage
    adds every historical contribution to its postings balance while the
    purchases never land, and net worth (§8) would count them on top of the
    holdings."""
    mapped = account_map or {}
    return frozenset(name for name in parsed.investment_accounts if name not in mapped)


def _unmapped_by_class(parsed: core_qif.QifFile, account_map: Mapping[str, str]) -> frozenset[str]:
    """Accounts the request does not map and the file names only in transfers
    with a class (``[Savings]/Trip``): left out like a skipped account. Before
    Purser read tags such a row was a category's, so the request that imported
    it names no account for it."""
    classed: set[str] = set()
    plain: set[str] = set()
    for rows in parsed.transactions.values():
        for row in rows:
            for line in row.splits or (row,):
                if line.transfer_account is not None:
                    (classed if line.tags else plain).add(line.transfer_account)
    return frozenset(classed - plain - parsed.transactions.keys() - account_map.keys())


def _classify(
    collected: _Collected,
    existing: set[str],
    promotable: set[str],
    uncleared_rule: UnclearedRule | UnclearedRules | None = None,
    one_legs: dict[str, bool] | None = None,
    unlinked: Counter[_Side] | None = None,
) -> tuple[dict[str, _Counts], list[_Action]]:
    """Deterministic dry-run: classify every row into exactly one bucket and
    emit the actions commit will execute. ``existing`` is the set of content
    hashes already in the DB, so a re-import produces zero new rows;
    ``planned`` dedups within this run, so a hash is created at most once.
    Identical rows reach this point as distinct occurrences (decision 68).

    ``promotable`` (a subset of ``existing``, see :func:`_promotable_hashes`)
    holds the ``expected`` rows a file import created that may still post: a
    row whose identity is one of them and which the file now MARKS cleared
    promotes that row instead of deduping (decision 60, #310). Only the row's
    own mark counts — an account without marks is cleared by convention, which
    is no evidence that anything cleared since.

    ``uncleared_rule`` decides the rows that would land ``expected`` and are
    dated before its day: ``post`` lands them posted (and posts, like a mark,
    an expected row an earlier import left for them), ``leave_out`` does not
    import them (``skipped_old_uncleared``). A transfer is decided as one, on
    the date it is booked.

    ``one_legs`` (:func:`_stored_one_legs`) says which stored one-leg rows a
    transfer of this file can be completed from (#849), and ``unlinked``
    (:func:`_unlinked_sides`) which sides of its transfers with a class an
    earlier import left as ordinary rows.

    Fills ``collected.booked_early``, ``left_uncleared``, ``created`` and
    ``one_sided``."""
    collected.booked_early = {}
    collected.left_uncleared = {}
    collected.created = {}
    collected.one_sided = {}
    counts: dict[str, _Counts] = defaultdict(_Counts)
    for name in collected.account_names:
        counts[name]  # materialize so every file account appears in per_account
    # Skipped (mapped-to-null) accounts: every row lands in skipped_unmapped.
    for name, n in collected.skipped_counts.items():
        counts[name].in_file += n
        counts[name].skipped_unmapped += n
    # Zero-amount rows: filtered in _collect, structurally non-importable.
    for name, n in collected.zero_counts.items():
        counts[name].in_file += n
        counts[name].skipped_zero_amount += n
    # Quicken reminder rows: filtered in _collect, never history.
    for name, n in collected.scheduled_counts.items():
        counts[name].in_file += n
        counts[name].skipped_scheduled += n
    # QIF investment-section records: filtered in _collect, never bank rows.
    for name, n in collected.investment_counts.items():
        counts[name].in_file += n
        counts[name].skipped_investment += n
    # Split-row sub-counts (decision 87): never buckets.
    for name, n in collected.split_transfer_counts.items():
        counts[name].split_transfers += n
    for name, n in collected.split_remainder_counts.items():
        counts[name].split_remainders += n
    actions: list[_Action] = []
    planned: set[str] = set()
    claimed: set[str] = set()  # promotions planned in this run

    def _seen(content_hash: str) -> bool:
        return content_hash in existing or content_hash in planned

    def _promote(content_hash: str, cleared_mark: bool) -> bool:
        """Plan the promotion of the expected row holding ``content_hash``;
        False when the row cannot or need not be promoted (it dedups)."""
        if not cleared_mark or content_hash not in promotable or content_hash in claimed:
            return False
        claimed.add(content_hash)
        actions.append(_Promote(content_hash=content_hash))
        return True

    ordinary = {item.content_hash for item in collected.row_items}

    def _promote_leg(leg: _Leg, content_hash: str, cleared_mark: bool) -> bool:
        """Promote ``leg``'s one-leg row, ``content_hash``. Not where its
        transfer has a class and an ordinary row of this file has that
        identity: the stored row is the ordinary one's."""
        if leg.classed and content_hash in ordinary:
            return False
        return _promote(content_hash, cleared_mark)

    rules = _uncleared_rules(uncleared_rule)

    def _old(names: Sequence[str], cleared: bool, when: date_type) -> str | None:
        """The rules' action for a row that would land expected, or None.
        ``names`` are the file accounts of its legs: one for a row, each leg's
        for a transfer, which posts when any leg's rule posts it and is left
        out only when every leg's rule leaves it out (issue #850)."""
        if cleared:
            return None
        actions = [
            rule.action if rule is not None and rule.applies(when) else None
            for rule in (rules.for_account(name) for name in names)
        ]
        if "post" in actions:
            return "post"
        if actions and all(action == "leave_out" for action in actions):
            return "leave_out"
        return None

    for item in collected.row_items:
        c = counts[item.qif_name]
        c.in_file += 1
        if not item.cutoff_ok:
            c.skipped_cutoff += 1
            continue
        rule = None if item.kind == "opening" else _old((item.qif_name,), item.cleared, item.date)
        if _seen(item.content_hash) or (
            item.alias_hash is not None and item.alias_hash in existing
        ):
            if item.kind == "flat":
                collected.one_sided.setdefault(item.qif_name, []).append(
                    (item.content_hash, item.date, item.amount)
                )
            # Opening balances always post, so there is never one to promote.
            if item.kind != "opening" and _promote(
                item.content_hash, item.cleared_mark or rule == "post"
            ):
                c.promoted += 1
            else:
                c.skipped_dedup += 1
            continue
        if rule == "leave_out":
            c.skipped_old_uncleared += 1
            collected.left_uncleared.setdefault(item.qif_name, []).append((item.date, item.amount))
            continue
        cleared = item.cleared or rule == "post"
        if rule == "post":
            c.old_uncleared_posted += 1
        planned.add(item.content_hash)
        collected.created.setdefault(item.qif_name, []).append((item.date, item.amount))
        if item.kind == "flat":
            collected.one_sided.setdefault(item.qif_name, []).append(
                (item.content_hash, item.date, item.amount)
            )
        if item.kind == "opening":
            # Always posted, whatever its mark: an opening balance is
            # bookkeeping, not a bank line, so no bank row will ever clear it.
            c.opening_balances += 1
            actions.append(
                _OpeningCreate(
                    qif_name=item.qif_name,
                    amount=item.amount,
                    date=item.date,
                    payee=item.payee,
                    content_hash=item.content_hash,
                    tags=item.tags,
                )
            )
        elif item.kind == "split":
            c.would_import += 1
            if not cleared:
                c.uncleared += 1
            actions.append(
                _SplitCreate(
                    qif_name=item.qif_name,
                    amount=item.amount,
                    date=item.date,
                    payee=item.payee,
                    description=item.description,
                    lines=item.lines,
                    content_hash=item.content_hash,
                    status=_status_for(cleared),
                )
            )
        else:
            c.would_import += 1
            if not cleared:
                c.uncleared += 1
            actions.append(
                _FlatCreate(
                    qif_name=item.qif_name,
                    amount=item.amount,
                    date=item.date,
                    payee=item.payee,
                    description=item.description,
                    qif_category=item.qif_category,
                    content_hash=item.content_hash,
                    status=_status_for(cleared),
                    placeholder=item.placeholder,
                    tags=item.tags,
                )
            )

    def _whole(row_hash: str | None) -> bool:
        """The ledger already holds this split row whole, lines unread."""
        return row_hash is not None and row_hash in existing

    def _stored(content_hash: str) -> bool:
        return content_hash in existing

    for group in collected.groups:
        _classify_group(
            group,
            counts,
            actions,
            planned,
            _seen,
            _promote,
            _promote_leg,
            _whole,
            _stored,
            _old,
            collected,
            one_legs or {},
            unlinked if unlinked is not None else Counter(),
        )

    return counts, actions


def _classify_group(
    group: _TransferGroup,
    counts: dict[str, _Counts],
    actions: list[_Action],
    planned: set[str],
    seen: Callable[[str], bool],
    promote: Callable[[str, bool], bool],
    promote_leg: Callable[[_Leg, str, bool], bool],
    whole: Callable[[str | None], bool],
    stored: Callable[[str], bool],
    old: Callable[[Sequence[str], bool, date_type], str | None],
    collected: _Collected,
    one_legs: dict[str, bool],
    unlinked: Counter[_Side],
) -> None:
    """Classify one transfer (both legs, or one if the file is single-sided).

    The four cases (both legs evaluated against BOTH mapped cutoffs; a missing
    cutoff passes):
      * older than both   -> the 2-leg transfer, unless a prior split already
                             left a flat leg (flat-hash guard) or it's a re-import.
      * inside both        -> skip; the feed owns that window.
      * split              -> a one-leg flat on the OLDER side; auto_link_pass
                             absorbs the feed counterpart later. Never 2-leg here.

    Status (decision 60): a 2-leg transfer lands ``expected`` only when NO leg
    in the file is cleared — once either bank has seen it the money has moved,
    and posting it keeps the cleared side's balance right (the other side's bank
    row is absorbed when it arrives, §5). A one-leg flat follows its own leg.
    The same rule promotes what an earlier import left ``expected`` (#310): the
    transfer when any leg is now marked cleared, a one-leg flat when its own
    leg is. Every leg is counted ``promoted`` or ``skipped_dedup`` then.

    A leg carved out of a split row (decision 87) is planned exactly like any
    other, but counts nowhere: its row already counts once (``tally``).

    A split row's transfer line whose WHOLE row the ledger already holds
    (``whole``; an earlier import read the row without its lines, as from a
    CSV export) is never booked: its money is inside that row. The other
    side, when the ledger lacks it, lands as a one-leg flat on its own
    account (decision 168). An import that read the lines left the transfer
    or its one-leg form behind, which the checks before this one find.

    A transfer an earlier import booked as a one-leg row, because the other
    side's account was left out then, is **completed** when this request
    imports both sides (#849): when the ledger lacks one side, and every
    side it holds is a one-leg row ``one_legs`` marks completable (live,
    posted, one-sided, unmatched, on an open account), the transfer is booked
    as a fresh import would book it, posted (the stored row's bank has seen
    it, decision 60), and each stored row is absorbed into it. The stored
    rows' legs count ``completed_transfers``, the others ``transfers``. A
    side held by a one-leg row that cannot be completed leaves the missing
    side unbooked, counted ``transfers_left_one_leg`` (and ``skipped_dedup``)
    on its leg; a stored row already merged or linked elsewhere dedups as
    before, its other side having taken it.

    A transfer with a class (``[Savings]/Trip``) was a category's row before
    Purser read tags, one in each register. When the file brings only one
    side, that side never brings in the other one where an earlier import may
    hold it: a side the ledger has is never completed, only posted by its own
    mark as the ordinary row it is, and a new one is booked alone when the
    other account has an ordinary row for it (``unlinked``), which leaves the
    pairing to the auto-link pass.
    """

    def tally(leg: _Leg) -> _Counts:
        return _Counts() if leg.carved else counts[leg.qif_name]

    for leg in group.legs:
        tally(leg).in_file += 1

    leg0 = group.legs[0]
    both_older = leg0.self_older and leg0.other_older
    both_inside = (not leg0.self_older) and (not leg0.other_older)

    if both_inside:
        for leg in group.legs:
            tally(leg).skipped_cutoff += 1
        return

    def _dedup_or_promoted(leg: _Leg, promoted: bool) -> None:
        if promoted:
            tally(leg).promoted += 1
        else:
            tally(leg).skipped_dedup += 1

    def _booked_early() -> None:
        """This transfer is in the ledger (or about to be) as two legs on its
        booked date: note each leg whose own row is dated later."""
        for leg in group.legs:
            if leg.booked != leg.date:
                collected.booked_early.setdefault(leg.qif_name, []).append(
                    (leg.booked, leg.date, leg.amount)
                )

    def _transfer(status: core.Status, legs: Sequence[_Leg]) -> _TransferCreate:
        """The transfer, with the tags of ``legs``, the sides this run adds."""
        from_name, to_name = (
            (leg0.qif_name, leg0.other_name)
            if leg0.amount < 0
            else (leg0.other_name, leg0.qif_name)
        )
        return _TransferCreate(
            from_name=from_name,
            to_name=to_name,
            amount=abs(leg0.amount),
            date=leg0.booked,
            description=leg0.description if leg0.has_description else None,
            content_hash=group.transfer_hash,
            status=status,
            tags=tuple(dict.fromkeys(tag for leg in legs for tag in leg.tags)),
        )

    def _complete(held: list[_Leg]) -> None:
        """Book the transfer and absorb the one-leg rows ``held`` (#849)."""
        planned.add(group.transfer_hash)
        new: list[_Leg] = []
        for leg in group.legs:
            if any(leg is stored_leg for stored_leg in held):
                tally(leg).completed_transfers += 1
            else:
                new.append(leg)
                tally(leg).transfers += 1
                collected.created.setdefault(leg.qif_name, []).append((leg.date, leg.amount))
        _booked_early()
        actions.append(
            _Complete(
                transfer=_transfer(core.Status.POSTED, new),
                one_legs=[(leg.qif_name, leg.flat_hash, leg.amount) for leg in held],
            )
        )

    if both_older:
        # The flat-hash half of the guard asks the LEDGER, not this run's
        # plan: it exists for a one-leg row an earlier import left. A row this
        # run has only just planned under the same hash (an ordinary row, or
        # another transfer's one-leg form, that agrees with a leg on date,
        # amount and description) is a different row, and taking it for this
        # transfer dropped the transfer (#810).
        any_cleared = any(leg.cleared for leg in group.legs)
        rule = old([leg.qif_name for leg in group.legs], any_cleared, leg0.booked)
        guard = seen(group.transfer_hash) or any(stored(leg.flat_hash) for leg in group.legs)
        if guard:
            if seen(group.transfer_hash):
                marked = any(leg.cleared_mark for leg in group.legs) or rule == "post"
                promoted = promote(group.transfer_hash, marked)
                for leg in group.legs:
                    _dedup_or_promoted(leg, promoted)
                _booked_early()  # the ledger holds it on the booked date
            elif leg0.classed and len(group.legs) == 1:
                marked = leg0.cleared_mark or rule == "post"
                _dedup_or_promoted(leg0, promote_leg(leg0, leg0.flat_hash, marked))
            else:
                held = [leg for leg in group.legs if stored(leg.flat_hash)]
                missing = {leg0.qif_name, leg0.other_name} - {leg.qif_name for leg in held}
                if (
                    missing
                    and all(one_legs.get(leg.flat_hash) is True for leg in held)
                    and not any(whole(leg.row_hash) for leg in group.legs)
                ):
                    _complete(held)
                    return
                kept = missing and any(one_legs.get(leg.flat_hash) is False for leg in held)
                # A prior split left one-leg rows: each marked leg promotes
                # its own.
                for leg in group.legs:
                    if kept and not stored(leg.flat_hash):
                        tally(leg).transfers_left_one_leg += 1
                    _dedup_or_promoted(
                        leg,
                        stored(leg.flat_hash) and promote_leg(leg, leg.flat_hash, leg.cleared_mark),
                    )
            return
        other_side = (leg0.other_name, leg0.date, leg0.amount)
        alone = leg0.classed and len(group.legs) == 1 and unlinked[other_side] > 0
        if alone:
            unlinked[other_side] -= 1
        elif not any(whole(leg.row_hash) for leg in group.legs):
            if rule == "leave_out":
                for leg in group.legs:
                    tally(leg).skipped_old_uncleared += 1
                    collected.left_uncleared.setdefault(leg.qif_name, []).append(
                        (leg.date, leg.amount)
                    )
                return
            planned.add(group.transfer_hash)
            cleared = any_cleared or rule == "post"
            for leg in group.legs:
                tally(leg).transfers += 1
                if not cleared:
                    tally(leg).uncleared += 1
                if rule == "post":
                    tally(leg).old_uncleared_posted += 1
                collected.created.setdefault(leg.qif_name, []).append((leg.date, leg.amount))
            _booked_early()
            actions.append(_transfer(_status_for(cleared), group.legs))
            return

    # Split: the leg on the older side degrades to a one-leg flat; the inside
    # side is skipped (the feed owns it). A leg whose whole row is already in
    # the ledger is skipped too, and its counterpart lands the same way. A
    # transfer the ledger already holds whole, booked by a run with other
    # cutoffs, is never booked again as a one-leg row (#837). One side of a
    # transfer with a class lands alone when the other is an ordinary row.
    if seen(group.transfer_hash):
        promoted = promote(
            group.transfer_hash, any(leg.cleared_mark for leg in group.legs if leg.self_older)
        )
        for leg in group.legs:
            if leg.self_older:
                _dedup_or_promoted(leg, promoted)
            else:
                tally(leg).skipped_cutoff += 1
        _booked_early()
        return
    for leg in group.legs:
        c = tally(leg)
        if not leg.self_older:
            c.skipped_cutoff += 1
            continue
        flat_hash = _one_leg_hash(leg, planned, stored)
        rule = old((leg.qif_name,), leg.cleared, leg.date)
        if seen(flat_hash):
            collected.one_sided.setdefault(leg.qif_name, []).append(
                (flat_hash, leg.date, leg.amount)
            )
            marked = leg.cleared_mark or rule == "post"
            _dedup_or_promoted(leg, promote_leg(leg, flat_hash, marked))
            continue
        if whole(leg.row_hash):
            c.skipped_dedup += 1
            continue
        if rule == "leave_out":
            c.skipped_old_uncleared += 1
            collected.left_uncleared.setdefault(leg.qif_name, []).append((leg.date, leg.amount))
            continue
        cleared = leg.cleared or rule == "post"
        if rule == "post":
            c.old_uncleared_posted += 1
        planned.add(flat_hash)
        c.one_leg_transfers += 1
        if not cleared:
            c.uncleared += 1
        collected.created.setdefault(leg.qif_name, []).append((leg.date, leg.amount))
        collected.one_sided.setdefault(leg.qif_name, []).append((flat_hash, leg.date, leg.amount))
        actions.append(
            _FlatCreate(
                qif_name=leg.qif_name,
                amount=leg.amount,
                date=leg.date,
                payee=None,
                description=leg.description,
                qif_category=None,
                content_hash=flat_hash,
                status=_status_for(cleared),
                leg=leg,
                tags=leg.tags,
            )
        )


def _one_leg_hash(leg: _Leg, planned: set[str], stored: Callable[[str], bool]) -> str:
    """The identity a leg takes as a one-leg flat.

    Its flat hash — unless another leg of THIS run has just claimed that hash
    for a row the ledger does not hold yet. That happens when two transfers
    out of one account, to two different accounts, agree on date, amount and
    description and both degrade (two equal contributions on one day to two
    investment accounts left out of the import): a leg's flat hash is numbered
    only among its own transfer's legs (decision 68), so both carry the same
    one. The second was then taken for a duplicate and dropped, and the
    account came up short by its amount (#810). It takes the next occurrence
    instead, exactly as the second of two identical flat rows does.

    Nothing stored is renumbered: once the ledger holds the hash, every leg
    carrying it dedups against it as before, so a re-import creates nothing,
    and the twin's own identity is among the hashes looked up."""
    content_hash = leg.flat_hash
    occurrence = 1
    while content_hash in planned and not stored(content_hash):
        occurrence += 1
        content_hash = leg.flat_hash_at(occurrence)
    return content_hash


# ---------------------------------------------------------------------------
# DB reads (preview + commit share these)
# ---------------------------------------------------------------------------


def _existing_hashes(session: Session, hashes: set[str]) -> set[str]:
    """Which of ``hashes`` already exist in the ledger — chunked IN queries."""
    if not hashes:
        return set()
    found: set[str] = set()
    hash_list = list(hashes)
    for start in range(0, len(hash_list), _HASH_CHUNK):
        chunk = hash_list[start : start + _HASH_CHUNK]
        rows = session.execute(
            select(Transaction.content_hash).where(Transaction.content_hash.in_(chunk))
        ).scalars()
        found.update(h for h in rows if h is not None)
    return found


def _promotable_hashes(session: Session, hashes: set[str]) -> set[str]:
    """Which of ``hashes`` belong to an ``expected`` row a file import created
    that a re-import marking it cleared may post (decision 60, #310).

    Only a file import's own forecast row qualifies: origin ``import`` with no
    source fetch (never a feed row) and no schedule (never a schedule
    instance). Every real account it touches must carry no feed: on a
    feed-connected account the matcher settles the row against the bank's
    posted row when that arrives, and posting it here as well would count that
    bank line twice. It must be open too — closing an account voids its
    expected rows, so this is a backstop: a closed account takes no changes.
    """
    if not hashes:
        return set()
    feed_or_closed = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Posting.transaction_id == Transaction.id,
            Account.is_virtual.is_(False),
            or_(Account.connection_id.is_not(None), Account.closed_at.is_not(None)),
        )
        .exists()
    )
    found: set[str] = set()
    hash_list = list(hashes)
    for start in range(0, len(hash_list), _HASH_CHUNK):
        chunk = hash_list[start : start + _HASH_CHUNK]
        rows = session.execute(
            select(Transaction.content_hash).where(
                Transaction.content_hash.in_(chunk),
                Transaction.status == core.Status.EXPECTED.value,
                Transaction.origin == core.Origin.IMPORT.value,
                Transaction.source_fetch_id.is_(None),
                Transaction.schedule_id.is_(None),
                ~feed_or_closed,
            )
        ).scalars()
        found.update(h for h in rows if h is not None)
    return found


def _stored_one_legs(
    session: Session,
    collected: _Collected,
    existing: set[str],
    account_ids: dict[str, uuid.UUID | None],
) -> dict[str, bool]:
    """For each one-leg row the ledger holds for a transfer of this file that
    it does not hold as a transfer (#849): whether that row can be completed
    into the transfer. Keyed by the row's content hash; True when the row
    that carries it now (``lineage.current_rows``: through corrections) is
    posted, still one-sided (one real leg, not a split), held by no live
    match, on an open account, and on the account the request maps its file
    account to (``account_ids``); False when it is live but one of those
    fails. A row merged, absorbed or converted since (no longer a live
    one-sided row) is absent: its other side was taken care of there."""
    candidates = {
        leg.flat_hash: leg.qif_name
        for group in collected.groups
        if group.transfer_hash not in existing
        for leg in group.legs
        if leg.flat_hash in existing
    }
    if not candidates:
        return {}
    from purser import lineage as bank_lineage
    from purser import matching

    by_id: dict[uuid.UUID, str] = {}
    hash_list = list(candidates)
    for start in range(0, len(hash_list), _HASH_CHUNK):
        chunk = hash_list[start : start + _HASH_CHUNK]
        for tx_id, content_hash in session.execute(
            select(Transaction.id, Transaction.content_hash).where(
                Transaction.content_hash.in_(chunk)
            )
        ).all():
            if content_hash is not None:
                by_id[tx_id] = content_hash
    current = bank_lineage.current_rows(session, set(by_id))
    heads = {
        tx.id: tx
        for tx in session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(id_in(Transaction.id, set(current.values())))
        ).scalars()
    }
    live = [
        tx
        for tx in heads.values()
        if tx.status in ("pending", "posted", "expected")
        and tx.superseded_by is None
        and tx.split_account_id is None
        and len([p for p in tx.postings if not p.account.is_virtual]) == 1
    ]
    matched = matching._live_matches_on_lineage(session, live)
    states: dict[str, bool] = {}
    for tx in live:
        real = next(p for p in tx.postings if not p.account.is_virtual)
        for row_id, head_id in current.items():
            if head_id == tx.id:
                content_hash = by_id[row_id]
                states[content_hash] = (
                    tx.status == core.Status.POSTED.value
                    and tx.id not in matched
                    and real.account.closed_at is None
                    and real.account_id == account_ids.get(candidates[content_hash])
                )
    return states


def _unlinked_sides(
    session: Session,
    collected: _Collected,
    existing: set[str],
    account_ids: dict[str, uuid.UUID | None],
) -> Counter[_Side]:
    """Of the transfers with a class that the file brings one new side of: how
    many ordinary rows an earlier import left for the other side. Such a row is
    on the other side's account and date, with a category line of this side's
    amount (a split has one per transfer line), and is still live and one-sided
    (through corrections, as :func:`_stored_one_legs`)."""
    wanted: dict[tuple[uuid.UUID, date_type, Decimal], set[_Side]] = {}
    for group in collected.groups:
        leg = group.legs[0]
        account_id = account_ids.get(leg.other_name)
        if (
            leg.classed
            and len(group.legs) == 1
            and account_id is not None
            and existing.isdisjoint((group.transfer_hash, leg.flat_hash))
        ):
            side = (leg.other_name, leg.date, leg.amount)
            wanted.setdefault((account_id, leg.date, leg.amount), set()).add(side)
    if not wanted:
        return Counter()
    from purser import lineage as bank_lineage

    own, line = aliased(Posting), aliased(Posting)
    own_account, line_account = aliased(Account), aliased(Account)
    dates = {when for _, when, _ in wanted}
    found = [
        (tx_id, wanted[key])
        for tx_id, *held in session.execute(
            select(Transaction.id, own.account_id, Transaction.date, line.amount)
            .join(own, own.transaction_id == Transaction.id)
            .join(own_account, own_account.id == own.account_id)
            .join(line, line.transaction_id == Transaction.id)
            .join(line_account, line_account.id == line.account_id)
            .where(
                id_in(own.account_id, {account_id for account_id, _, _ in wanted}),
                Transaction.date == any_(literal(list(dates), ARRAY(DATE))),
                Transaction.origin == core.Origin.IMPORT.value,
                Transaction.source_fetch_id.is_(None),
                own_account.is_virtual.is_(False),
                line_account.is_virtual.is_(True),
            )
        )
        if (key := (held[0], held[1], held[2])) in wanted
    ]
    current = bank_lineage.current_rows(session, {tx_id for tx_id, _ in found})
    real = (
        select(func.count())
        .select_from(Posting)
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == Transaction.id, Account.is_virtual.is_(False))
        .scalar_subquery()
    )
    live = set(
        session.scalars(
            select(Transaction.id).where(
                id_in(Transaction.id, set(current.values())),
                Transaction.status.in_(("pending", "posted", "expected")),
                Transaction.superseded_by.is_(None),
                real == 1,
            )
        )
    )
    return Counter(side for tx_id, sides in found if current[tx_id] in live for side in sides)


def _earliest_feed_date(session: Session, account_id: uuid.UUID) -> date_type | None:
    """Earliest feed-sourced (source_fetch_id set) transaction date on an
    account, any status including void — None when the feed hasn't touched it."""
    return session.execute(
        select(func.min(Transaction.date))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(Posting.account_id == account_id, Transaction.source_fetch_id.is_not(None))
    ).scalar_one()


def _sign_block(txns: list[core_qif.QifTransaction], *, mapped_type: str | None) -> dict[str, Any]:
    """Sign diagnostic over the file's NON-transfer rows (raw amounts, so the
    suggestion is stable regardless of the invert option). ``suspect`` drives
    the invert default: true when a card/loan file looks income-positive.
    Investment-section records are not bank rows and never count."""
    positive = Decimal("0")
    negative = Decimal("0")
    pos_count = 0
    neg_count = 0
    for t in txns:
        if t.transfer_account is not None or t.investment:
            continue
        if t.amount > 0:
            positive += t.amount
            pos_count += 1
        elif t.amount < 0:
            negative += t.amount
            neg_count += 1
    net = positive + negative
    suspect = mapped_type in SUSPECT_TYPES and (net > 0 or pos_count > neg_count)
    return {
        "positive": str(positive),
        "negative": str(negative),
        "net": str(net),
        "suspect": suspect,
    }


# ---------------------------------------------------------------------------
# Preview (read-only)
# ---------------------------------------------------------------------------


def preview(
    session: Session,
    content: str,
    *,
    date_format: str = "mdy",
    account_map: dict[str, str] | None = None,
    account_options: dict[str, QifAccountOptions] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    fmt: str = "qif",
    column_map: dict[str, str] | None = None,
    skip: frozenset[str] = frozenset(),
    parsed: core_qif.QifFile | None = None,
    planned: frozenset[str] = frozenset(),
    uncleared_rule: UnclearedRule | UnclearedRules | None = None,
    balance_only_categories: Collection[str] | None = None,
    category_map: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """DB-aware, strictly read-only mapping preview.

    Resolves the provided ``account_map`` (unknown targets -> LedgerError, 422
    at the API, exactly like import), computes per-account ``default_cutoff`` +
    sign diagnostic, and returns REAL dedup/cutoff counts for the given options.
    Writes nothing.

    ``fmt`` selects the parser (``qif``/``csv``); ``column_map`` is threaded to
    the CSV parser; ``skip`` names file accounts mapped to null (their rows are
    counted ``skipped_unmapped``, never imported). QIF and CSV share every step
    from here on — the dry-run is exact for both. An investment account the
    map leaves out is skipped the same way (``_unmapped_investment``).

    ``planned`` names file accounts the commit will create (``new_accounts``
    there): mapped for every rule, with no Purser account to show yet.
    ``uncleared_rule`` is :class:`UnclearedRule`. ``balance_only_categories``
    names the file categories whose lines go to the balance-adjustments
    category (#983); ``balance_only`` reports what that takes out of spending
    and income, with ``category_map`` (a caller that has one) counted too.
    """
    check_request_accounts(account_map, account_options, category_map=category_map)
    balance_names = check_balance_only(balance_only_categories, category_map)
    effective_map = balance_map(category_map, balance_names)
    parsed = _parse_content(
        content,
        fmt=fmt,
        date_format=date_format,
        column_map=column_map,
        parsed=parsed,
        skip=skip,
    )
    unmatched = _map_warnings(parsed, category_map)
    options = account_options or {}
    account_map = account_map or {}
    effective_map = _rooted(parsed, options, effective_map)
    named = {**account_map, **dict.fromkeys(planned, "")}
    skip = skip | _unmapped_investment(parsed, named) | _unmapped_by_class(parsed, named)

    mapped: dict[str, Account] = {}
    for qif_name, ref in account_map.items():
        mapped[qif_name] = ledger_service.resolve_account(session, ref)

    matcher = _override_matcher(session, category_overrides)
    _check_account_targets(matcher, {*parsed.transactions, *account_map, *planned, *skip})
    _check_left_out_categories(session, options)
    collected = _collect(
        parsed, options, skip=skip, fallback=_FALLBACK_DESCRIPTION[fmt], matcher=matcher
    )
    existing = _existing_hashes(session, collected.all_hashes)
    account_ids: dict[str, uuid.UUID | None] = {name: acct.id for name, acct in mapped.items()}
    counts, _actions = _classify(
        collected,
        existing,
        _promotable_hashes(session, existing),
        uncleared_rule,
        _stored_one_legs(session, collected, existing, account_ids),
        _unlinked_sides(session, collected, existing, account_ids),
    )
    # The commit refuses to write to a closed account (the ledger's
    # read-only check): the preview refuses the same request (#1106 review).
    written = _written_accounts(_actions)
    for qif_name, target in mapped.items():
        if target.closed_at is not None and not target.is_virtual and qif_name in written:
            raise AccountClosedError(target.path)
    # What each override would decide, and each file category's lines before
    # and after: the numbers the commit reports for the same request (#812).
    decisions = _override_decisions(collected, matcher)
    override_report = _override_report(collected, _actions, decisions, matcher, balance_names)

    account_types = dict(parsed.accounts)
    accounts_out: list[dict[str, Any]] = []
    for name in parsed.transactions:
        acct = mapped.get(name)
        file_type = account_types.get(name, "checking")
        mapped_out: dict[str, Any] | None = None
        default_cutoff: str | None = None
        if acct is not None:
            mapped_out = {"id": str(acct.id), "path": acct.path, "type": acct.type}
            earliest = _earliest_feed_date(session, acct.id)
            if earliest is not None:
                default_cutoff = (earliest - cutoff_margin(fmt)).isoformat()
        sign = _sign_block(
            parsed.transactions[name], mapped_type=acct.type if acct is not None else file_type
        )
        accounts_out.append(
            {
                "name": name,
                "type": file_type,
                "mapped": mapped_out,
                "transactions": len(parsed.transactions[name]),
                "default_cutoff": default_cutoff,
                "counts": counts[name].as_dict(),
                "sign": sign,
            }
        )

    dates = [t.date for txns in parsed.transactions.values() for t in txns if not t.investment]
    return {
        "accounts": accounts_out,
        "new_transactions": new_transactions(_actions),
        "categories": sorted(_file_categories(parsed)),
        "date_range": {
            "start": min(dates).isoformat() if dates else None,
            "end": max(dates).isoformat() if dates else None,
        },
        "total_transactions": sum(len(txns) for txns in parsed.transactions.values()),
        **override_report,
        **_balance_only_report(collected, _actions, decisions, effective_map, balance_names),
        **_planned_categories(session, _actions, decisions, effective_map, options, skip),
        "tags": import_tags.ImportTags(session, _tagged(_actions)).report(),
        "warnings": unmatched,
    }


def _file_categories(parsed: core_qif.QifFile) -> set[str]:
    """Every category a row or a split line of the file names."""
    rows = [t for txns in parsed.transactions.values() for t in txns if not t.investment]
    named = {t.category for t in rows} | {line.category for t in rows for line in t.splits}
    return {category for category in named if category}


# The most ``category_map`` entries the warning below names.
_UNMATCHED_SHOWN = 10


def _map_warnings(
    parsed: core_qif.QifFile, category_map: Mapping[str, str | None] | None
) -> list[dict[str, Any]]:
    """The ``category_map`` entries that match no category in the file, as one
    warning: in a saved request, a category since renamed, or one written with
    a class (``Food/Trip`` is the category ``Food`` and the tag ``Trip``, so
    those are named first)."""
    unused = (category_map or {}).keys() - _file_categories(parsed)
    if not unused:
        return []
    names = sorted(unused, key=lambda name: ("/" not in name, name))
    shown = ", ".join(repr(name[:80]) for name in names[:_UNMATCHED_SHOWN])
    more = len(names) - _UNMATCHED_SHOWN
    message = (
        f"{len(names):,} name(s) in category_map match no category in the file, so they do "
        f"nothing: {shown}{f' and {more:,} more' if more > 0 else ''}."
    )
    if "/" in names[0]:
        message += " In a QIF file what follows a slash is a tag: name the category without it."
    return [{"code": "category_map_unmatched", "count": len(names), "message": message}]


def new_transactions(actions: Sequence["_Action"]) -> int:
    """The transactions a plan adds to the ledger: each row, split row and
    opening balance once, each transfer once for both its sides (a
    completed one-leg transfer too). A promotion posts a row already there
    and adds none. The preview and the commit report this same number."""
    return sum(
        isinstance(
            action, _FlatCreate | _SplitCreate | _OpeningCreate | _TransferCreate | _Complete
        )
        for action in actions
    )


def _tagged(actions: Sequence["_Action"]) -> list[tuple[str, ...]]:
    """The tags the file names on each transaction the plan adds, on it or
    on its lines; one without any is left out."""
    out = []
    for action in actions:
        if isinstance(action, _Promote):
            continue
        if isinstance(action, _SplitCreate):
            tags = tuple(tag for line in action.lines for tag in line.tags)
        else:
            tags = action.transfer.tags if isinstance(action, _Complete) else action.tags
        if tags:
            out.append(tags)
    return out


def _written_accounts(actions: Sequence["_Action"]) -> set[str]:
    """The file accounts the plan books a row or a leg on. A promotion of
    an earlier ``expected`` row is not counted: it names its row by hash."""
    out: set[str] = set()
    for action in actions:
        if isinstance(action, _FlatCreate | _SplitCreate | _OpeningCreate):
            out.add(action.qif_name)
        elif isinstance(action, _TransferCreate):
            out |= {action.from_name, action.to_name}
        elif isinstance(action, _Complete):
            out |= {action.transfer.from_name, action.transfer.to_name}
            out |= {name for name, _hash, _amount in action.one_legs}
    return out


# ---------------------------------------------------------------------------
# Import (commit)
# ---------------------------------------------------------------------------


def import_qif(
    session: Session,
    *,
    content: str,
    account_map: dict[str, str],
    category_map: dict[str, str | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    date_format: str = "mdy",
    account_options: dict[str, QifAccountOptions] | None = None,
    fmt: str = "qif",
    column_map: dict[str, str] | None = None,
    skip: frozenset[str] = frozenset(),
    parsed: core_qif.QifFile | None = None,
    new_accounts: dict[str, NewAccount] | None = None,
    uncleared_rule: UnclearedRule | UnclearedRules | None = None,
    balance_only_categories: Collection[str] | None = None,
    token: ApiToken | None,
) -> dict[str, Any]:
    """Import a QIF or CSV export. Idempotent under any option combination:
    re-running the SAME request produces zero new rows.

    account_map: file account name -> Purser account ref (id or path). A
    single-account file uses the parser's __default__ name. account_options:
    per-file-account cutoff/invert (keys match account_map; ``__default__``
    is honored as a fallback). ``fmt`` selects the parser (``qif``/``csv``);
    ``column_map`` is threaded to the CSV parser; ``skip`` names file accounts
    mapped to null (their rows are counted ``skipped_unmapped``, never imported,
    and transfers into them degrade to a one-leg flat on the imported side).
    An investment account ``account_map`` leaves out is skipped the same way
    (``_unmapped_investment``, issue #274); its investment-section records are
    counted ``skipped_investment`` either way.

    ``parsed`` is a file the caller read itself (``fmt="quicken"``, a Quicken
    for Mac data file): ``content`` is then the text to archive, not parsed.
    ``new_accounts`` (file account name -> the account to create for it) are
    created after the archive and before any row, each audited
    ``account.create``; the result then lists ``accounts_created``.

    ``balance_only_categories`` (#983) sends those file categories' lines to
    the balance-adjustments category, as a ``category_map`` entry to it
    would. Every target the request names (``category_map``, the overrides,
    ``left_out_category``) and those names are checked before the archive
    or any write (#984), as the preview checks them.
    """
    check_request_accounts(account_map, account_options, category_map=category_map)
    check_category_map(session, category_map or {})
    balance_names = check_balance_only(balance_only_categories, category_map)
    request_map = category_map
    category_map = balance_map(category_map, balance_names)
    matcher = _override_matcher(session, category_overrides)
    _check_left_out_categories(session, account_options or {})
    parsed = _parse_content(
        content,
        fmt=fmt,
        date_format=date_format,
        column_map=column_map,
        parsed=parsed,
        skip=skip,
    )
    new_accounts = new_accounts or {}
    both = sorted(set(new_accounts) & set(account_map))
    if both:
        raise LedgerError(f"file account {both[0]!r} is both mapped and created")
    _check_account_targets(matcher, {*parsed.transactions, *account_map, *new_accounts, *skip})
    account_map = dict(account_map)
    options = account_options or {}
    # One path per file category, whatever the sign of each row (#821).
    category_map = _rooted(parsed, options, category_map)
    actor = token.id if token else None
    raw = _archive_upload(session, content, source=fmt)

    accounts_created: list[str] = []
    created_for: dict[str, str] = {}
    for qif_name, new in new_accounts.items():
        created = ledger_service.create_account(
            session,
            name=new.name,
            type_=new.type,
            path=new.path,
            currency=new.currency,
            actor_token_id=actor,
        )
        account_map[qif_name] = str(created.id)
        accounts_created.append(created.path)
        created_for[qif_name] = created.path
    skip = (
        skip | _unmapped_investment(parsed, account_map) | _unmapped_by_class(parsed, account_map)
    )

    resolved: dict[str, Account] = {}
    for qif_name in parsed.transactions:
        if qif_name in skip:
            continue
        if qif_name not in account_map:
            raise LedgerError(f"no mapping for file account {qif_name!r}")
        resolved[qif_name] = ledger_service.resolve_account(session, account_map[qif_name])

    def _resolve(name: str) -> Account:
        if name not in resolved:
            if name not in account_map:
                raise LedgerError(f"transfer references unmapped file account {name!r}")
            resolved[name] = ledger_service.resolve_account(session, account_map[name])
        return resolved[name]

    collected = _collect(
        parsed, options, skip=skip, fallback=_FALLBACK_DESCRIPTION[fmt], matcher=matcher
    )
    existing = _existing_hashes(session, collected.all_hashes)
    # The other side of a transfer with a class is looked up below, its
    # register in the file or not.
    for group in collected.groups:
        for leg in group.legs:
            if leg.classed and leg.other_name in account_map:
                _resolve(leg.other_name)
    account_ids: dict[str, uuid.UUID | None] = {name: a.id for name, a in resolved.items()}
    counts, actions = _classify(
        collected,
        existing,
        _promotable_hashes(session, existing),
        uncleared_rule,
        _stored_one_legs(session, collected, existing, account_ids),
        _unlinked_sides(session, collected, existing, account_ids),
    )
    # Decided on the plan, before anything is written, so the preview's
    # numbers are the commit's (#812, decision 166).
    decisions = _override_decisions(collected, matcher)
    override_report = _override_report(collected, actions, decisions, matcher, balance_names)
    balance_report = _balance_only_report(
        collected, actions, decisions, category_map, balance_names
    )

    created_categories: set[str] = set()
    # A history names the same few hundred categories on every row; each is
    # looked up once per import (#810: a whole Quicken file is tens of
    # thousands of rows).
    category_cache: dict[str, Account] = {}
    transfers_created = 0
    # One-leg rows of transfers the file links to a mapped account (#985).
    named: dict[uuid.UUID, tuple[_Leg, Account]] = {}
    # The tags the file names, made before the rows (decision 520).
    file_tags = import_tags.ImportTags(session, _tagged(actions))
    file_tags.create(parsed.tag_descriptions, token_id=actor)
    # The bank rows this import created: the result says how many of them
    # have no category (#796).
    created_rows: list[uuid.UUID] = []

    for action in actions:
        if isinstance(action, _OpeningCreate):
            account = _resolve(action.qif_name)
            # Against the system account a starting balance uses, never a
            # category: an opening balance is neither income nor spending
            # (issue #860). Its identity is unchanged.
            category = ledger_service.opening_balances_account(session)
            tx = ledger_service.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=action.amount,
                date=action.date,
                payee_name=action.payee,
                description="Opening balance",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=action.content_hash,
                system_leg=True,
            )
            file_tags.on(tx.id, action.tags)
        elif isinstance(action, _FlatCreate):
            account = _resolve(action.qif_name)
            override = decisions.get((action.content_hash, 0))
            (target,) = _category_targets(action, decisions, options, skip, category_map)
            category = _category_for(
                session,
                target,
                action.amount,
                payee=action.payee,
                account=account,
                actor=actor,
                created=created_categories,
                cache=category_cache,
            )
            tx = ledger_service.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=action.amount,
                date=action.date,
                payee_name=action.payee,
                description=action.description,
                requested_status=action.status,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=action.content_hash,
            )
            created_rows.append(tx.id)
            file_tags.on(tx.id, action.tags)
            if (
                action.leg is not None
                and action.leg.other_name not in skip
                and action.status == core.Status.POSTED
            ):
                # The file links this row to an account whose side the feed
                # brings: the auto-link pass pairs it with that side (#985).
                named[tx.id] = (action.leg, _resolve(action.leg.other_name))
            if override is not None:
                _record_override(
                    session,
                    tx,
                    actor=actor,
                    fmt=fmt,
                    split=False,
                    decided=[(0, action.qif_category, override)],
                )
        elif isinstance(action, _SplitCreate):
            account = _resolve(action.qif_name)
            decided = [
                (position, line.category, chosen)
                for position, line in enumerate(action.lines)
                if (chosen := decisions.get((action.content_hash, position))) is not None
            ]
            targets = _category_targets(action, decisions, options, skip, category_map)
            lines = [
                core.SplitLine(
                    category_id=_category_for(
                        session,
                        target,
                        line.amount,
                        payee=None,
                        account=account,
                        actor=actor,
                        created=created_categories,
                        cache=category_cache,
                    ).id,
                    amount=line.amount,
                    memo=line.memo,
                    tags=file_tags.ids(line.tags),
                )
                for target, line in zip(targets, action.lines, strict=True)
            ]
            tx = ledger_service.create_split_transaction(
                session,
                account_ref=str(account.id),
                amount=action.amount,
                lines=lines,
                date=action.date,
                payee_name=action.payee,
                description=action.description,
                requested_status=action.status,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=action.content_hash,
            )
            created_rows.append(tx.id)
            if any(line.tags for line in action.lines):
                file_tags.on_lines(tx.id)
            if decided:
                _record_override(session, tx, actor=actor, fmt=fmt, split=True, decided=decided)
        elif isinstance(action, _Promote):
            _promote_cleared(session, action.content_hash, actor=actor, fmt=fmt)
        elif isinstance(action, _Complete):
            tx = _complete_transfer(session, action, _resolve, actor=actor)
            file_tags.on(tx.id, action.transfer.tags, joined=True)
            transfers_created += 1
        else:
            outgoing = _resolve(action.from_name)
            incoming = _resolve(action.to_name)
            tx = ledger_service.create_transfer(
                session,
                from_account_ref=str(outgoing.id),
                to_account_ref=str(incoming.id),
                amount=action.amount,
                date=action.date,
                description=action.description,
                requested_status=action.status,
                token=None,
                origin=core.Origin.IMPORT,
                content_hash=action.content_hash,
            )
            file_tags.on(tx.id, action.tags)
            transfers_created += 1

    # Before the auto-link pass, which carries them to the transfer it makes.
    file_tags.put(token_id=actor)

    per_account = {name: counts[name].as_dict() for name in parsed.transactions}
    stats: dict[str, Any] = {
        "new_transactions": new_transactions(actions),
        "imported": sum(c.would_import for c in counts.values()),
        "skipped": sum(c.skipped_dedup for c in counts.values()),
        "transfers_created": transfers_created,
        "opening_balances": sum(c.opening_balances for c in counts.values()),
        "skipped_cutoff": sum(c.skipped_cutoff for c in counts.values()),
        "skipped_unmapped": sum(c.skipped_unmapped for c in counts.values()),
        "skipped_zero_amount": sum(c.skipped_zero_amount for c in counts.values()),
        "skipped_scheduled": sum(c.skipped_scheduled for c in counts.values()),
        "skipped_investment": sum(c.skipped_investment for c in counts.values()),
        "one_leg_transfers": sum(c.one_leg_transfers for c in counts.values()),
        # Expected rows the file now marks cleared, posted in place (#310);
        # counted per leg like `uncleared`.
        "promoted": sum(c.promoted for c in counts.values()),
        # File rows that landed `expected`, summed like `skipped`: a 2-leg
        # transfer counts once per leg the file carries.
        "uncleared": sum(c.uncleared for c in counts.values()),
        # Split rows (decision 87): transfer lines carved out as transfers,
        # and rows whose unexplained remainder went to the placeholder.
        "split_transfers": sum(c.split_transfers for c in counts.values()),
        "split_remainders": sum(c.split_remainders for c in counts.values()),
        # An uncleared rule (#810): rows left out, and rows landed posted
        # instead of expected. Both zero without a rule.
        "skipped_old_uncleared": sum(c.skipped_old_uncleared for c in counts.values()),
        "old_uncleared_posted": sum(c.old_uncleared_posted for c in counts.values()),
        # Transfers an earlier import booked one-legged, completed now (#849):
        # the legs that were one-leg rows, and the legs left unbooked because
        # the other side's row cannot be completed.
        "completed_transfers": sum(c.completed_transfers for c in counts.values()),
        "transfers_left_one_leg": sum(c.transfers_left_one_leg for c in counts.values()),
        # What goes to the balance-adjustments category, out of spending (#983).
        **balance_report,
    }
    if matcher is not None:
        # What each override decided (the preview's numbers), by its position
        # in the request; the definitions go to the audit row below.
        stats["category_overrides"] = override_report["category_overrides"]
        stats["category_overrides_unmatched"] = override_report["category_overrides_unmatched"]
        stats["category_overrides_unmatched_detail"] = override_report[
            "category_overrides_unmatched_detail"
        ]

    # Cross-source transfer pass: same-file pairs were linked above via the
    # [account] convention; this claims counterparts that arrived earlier
    # through SimpleFIN, and absorbs the one-leg degraded splits (DESIGN §5).
    from purser import transfers

    if len(actions) >= _ANALYZE_AFTER:
        # A large import is one transaction. Autovacuum can analyze the tables
        # while it runs, see none of its rows and record them as empty; the
        # auto-link pass then plans for empty tables and runs nested loops
        # over tens of thousands of rows for many minutes (seen at 30,000
        # rows). ANALYZE in this transaction counts its own rows. A role
        # that does not own the tables gets a warning, never an error.
        session.execute(text("ANALYZE transactions, postings"))
    stats.update(
        transfers.auto_link_pass(
            session, named={tx_id: account.id for tx_id, (_, account) in named.items()}
        )
    )
    # Those the pass could not pair, each with the opposite row the named
    # account holds nearest its date, to confirm in one call (#985).
    reveal = token is None or security.can_read(token.scopes)
    stats["transfers_unpaired"] = _unpaired_transfers(session, named, reveal=reveal)
    # Those it paired with a row that had a category, which the transfer
    # replaced (#1008).
    stats["transfers_paired"] = _paired_transfers(session, named, reveal=reveal)
    # What it left unlinked becomes the inbox's transfer_pair cards and the
    # transfer.candidate events (#386); its counts stay out of the import's.
    transfers.sync_candidate_suggestions(session, actor_token_id=actor)
    # Older history may have landed before an account's horizon: its starting
    # balance gives way by exactly those rows (decision 123). Never raises.
    from purser import starting_balance

    reseated = starting_balance.reseat_all(session)
    stats["uncategorized"] = _uncategorized_count(session, created_rows)

    result = {
        **stats,
        "categories_created": sorted(created_categories),
        "tags": file_tags.report(),
        "warnings": _map_warnings(parsed, request_map),
        "per_account": per_account,
        **({"accounts_created": accounts_created} if new_accounts else {}),
    }
    audit.record(
        session,
        actor_token_id=actor,
        action=f"{fmt}.import",
        entity_type="system",
        after={
            **result,
            **_override_audit(override_report, matcher),
            "raw_fetch_id": str(raw.id) if raw is not None else None,
            **({"starting_balances": reseated} if reseated else {}),
            # Which file account each created account is for: a later run of
            # the same request finds it there instead of refusing (#859).
            **({"accounts_created_for": created_for} if new_accounts else {}),
        },
    )
    return result


def _uncategorized_count(session: Session, ids: list[uuid.UUID]) -> int:
    """How many of the rows ``ids`` names still book a category or split
    line to an uncategorized category (#796): what the import leaves for the
    person to categorize. Pending and posted rows only, as Needs attention
    counts them: an uncleared row lands expected. A row the auto-link pass
    merged into a transfer is superseded, so it no longer counts."""
    if not ids:
        return 0
    from purser.review import LIVE_STATUSES, UNCATEGORIZED_PATHS

    return int(
        session.scalar(
            select(func.count(func.distinct(Transaction.id)))
            .join(Posting, Posting.transaction_id == Transaction.id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                id_in(Transaction.id, ids),
                Transaction.status.in_(LIVE_STATUSES),
                Transaction.superseded_by.is_(None),
                Account.path.in_(UNCATEGORIZED_PATHS),
            )
        )
        or 0
    )


# The most one-leg rows the result lists that the auto-link pass left
# unpaired (#985); ``transfers_unpaired.count`` counts them all.
_UNPAIRED_SHOWN = 100


def _unpaired_transfers(
    session: Session, named: dict[uuid.UUID, tuple[_Leg, Account]], *, reveal: bool = True
) -> dict[str, Any]:
    """The one-leg rows of transfers the file links to a mapped account that
    are still one-sided after the auto-link pass (#985): no posted row of
    the opposite amount on that account within the household's transfer
    window (decision 195), or the
    household option is "Recommend" (decision 186). Each comes with the nearest such
    row within ``TRANSFER_WINDOW_MAX_DAYS`` (``candidate``), when there is
    one, and the ``confirm_transfer`` arguments that pair the two. Rows the
    pass merged are not listed.

    ``reveal`` False (a token without ``read``, #1006): the candidate is a
    row the ledger holds, which a write-only token may not see (§7.2), so
    no row has one and ``candidates_withheld`` says why."""
    from purser import transfers
    from purser.core import matching as core_matching

    live = {
        row.id: row
        for row in session.execute(
            select(Transaction).where(
                id_in(Transaction.id, list(named)), Transaction.superseded_by.is_(None)
            )
        ).scalars()
        if row.status == core.Status.POSTED.value and not transfers.is_transfer(row)
    }
    if not live:
        return {"count": 0, "rows": [], "candidates_withheld": not reveal}
    pool = _pool_on({account.id for _, account in named.values()}, session)[0] if reveal else {}
    reach = core_matching.TRANSFER_WINDOW_MAX_DAYS
    # By (account, amount) and day, each day's rows earlier created first
    # (#1006): the nearest, then the earlier date, then the earlier row, as
    # a scan of the account's whole pool for each row found them.
    index = NearestByDay(
        ((account_id, number_key(other_amount)), other.date, other)
        for account_id, other, other_amount in sorted(
            (
                (account_id, other, other_amount)
                for account_id, rows in pool.items()
                for other, other_amount in rows
            ),
            key=lambda x: (x[1].date, x[1].created_at, str(x[1].id)),
        )
    )
    out: list[dict[str, Any]] = []
    for tx_id, row in sorted(live.items(), key=lambda kv: (kv[1].date, str(kv[0]))):
        leg, account = named[tx_id]
        amount = next(p.amount for p in row.postings if not p.account.is_virtual)
        found = index.nearest((account.id, number_key(-amount)), row.date, reach)
        best = None
        if found is not None:
            best = found.item
            found.take()
        outgoing, incoming = (row, best) if amount < 0 else (best, row)
        out.append(
            {
                "file_account": leg.qif_name,
                "transaction_id": str(row.id),
                "date": row.date.isoformat(),
                "amount": str(amount),
                "names_account": account.path,
                "candidate": (
                    {
                        "transaction_id": str(best.id),
                        "date": best.date.isoformat(),
                        "amount": str(-amount),
                    }
                    if best is not None
                    else None
                ),
                "confirm_transfer": (
                    {"outgoing_id": str(outgoing.id), "incoming_id": str(incoming.id)}
                    if best is not None and outgoing is not None and incoming is not None
                    else None
                ),
            }
        )
    return {"count": len(out), "rows": out[:_UNPAIRED_SHOWN], "candidates_withheld": not reveal}


def _paired_transfers(
    session: Session, named: dict[uuid.UUID, tuple[_Leg, Account]], *, reveal: bool = True
) -> dict[str, Any]:
    """The rows the auto-link pass paired with the one-leg rows of transfers
    the file links to a mapped account (#985) that had a category, which the
    transfer took the place of (#1008): each with the category it had, so a
    person sees which categorized rows (a deposit a rule called salary)
    became transfers, and can undo one (``POST /transactions/{id}/unlink-transfer``). An
    uncategorized row is not listed: nothing of a person's was replaced.

    ``reveal`` False (a token without ``read``, #1006): the rows are rows the
    ledger already held, so only ``count`` is given (``rows_withheld``)."""
    from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

    merged = {
        row.id: row.superseded_by
        for row in session.execute(
            select(Transaction).where(
                id_in(Transaction.id, list(named)), Transaction.superseded_by.is_not(None)
            )
        ).scalars()
        if row.superseded_by is not None
    }
    if not merged:
        return {"count": 0, "rows": [], "rows_withheld": not reveal}
    file_row_of = {transfer: row_id for row_id, transfer in merged.items()}
    placeholders = {UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME}
    out: list[dict[str, Any]] = []
    for other in session.execute(
        select(Transaction)
        .where(
            id_in(Transaction.superseded_by, list(file_row_of)),
            Transaction.id.not_in(list(merged)),
        )
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
    ).scalars():
        categories = sorted(
            {p.account.path for p in other.postings if p.account.is_virtual} - placeholders
        )
        real = [p for p in other.postings if not p.account.is_virtual]
        if not categories or len(real) != 1:
            continue
        assert other.superseded_by is not None
        leg, account = named[file_row_of[other.superseded_by]]
        out.append(
            {
                "file_account": leg.qif_name,
                "transaction_id": str(other.superseded_by),
                "date": other.date.isoformat(),
                "amount": str(real[0].amount),
                "names_account": account.path,
                "categories": categories,
            }
        )
    out.sort(key=lambda row: (row["date"], row["transaction_id"]))
    return {
        "count": len(out),
        "rows": out[:_UNPAIRED_SHOWN] if reveal else [],
        "rows_withheld": not reveal,
    }


def _pool_on(
    account_ids: set[uuid.UUID], session: Session
) -> tuple[dict[uuid.UUID, list[tuple[Transaction, Decimal]]], Any]:
    """The posted one-sided bank rows the transfer pool holds on these
    accounts, with each row's amount on its account."""
    from purser import matching

    rows, holds = matching.transfer_pool(session)
    out: dict[uuid.UUID, list[tuple[Transaction, Decimal]]] = {}
    for row in rows:
        if row.status != core.Status.POSTED.value or row.id in holds:
            continue
        leg = matching._real_leg(row)
        if leg is not None and leg.account_id in account_ids:
            out.setdefault(leg.account_id, []).append((row, Decimal(leg.amount)))
    return out, holds


def _complete_transfer(
    session: Session,
    action: _Complete,
    resolve: Callable[[str], Account],
    *,
    actor: uuid.UUID | None,
) -> Transaction:
    """Book the transfer ``action`` completes and absorb into it each one-leg
    row an earlier import left for it (#849), through the auto-link pass's
    own absorb (``transfer.absorb`` audit row, ``transfer.absorbed`` event,
    signal ``import``), so unlink resurrects the row as for any absorb. The
    row is the one carrying the stored row's bank line now (a correction's
    replacement). A row someone changed since the plan read it refuses the
    import, as a promotion does."""
    from purser import lineage as bank_lineage
    from purser import transfers

    spec = action.transfer
    transfer = ledger_service.create_transfer(
        session,
        from_account_ref=str(resolve(spec.from_name).id),
        to_account_ref=str(resolve(spec.to_name).id),
        amount=spec.amount,
        date=spec.date,
        description=spec.description,
        requested_status=spec.status,
        token=None,
        origin=core.Origin.IMPORT,
        content_hash=spec.content_hash,
    )
    for qif_name, content_hash, amount in action.one_legs:
        stored = session.execute(
            select(Transaction.id).where(Transaction.content_hash == content_hash)
        ).scalar_one()
        head = session.get(Transaction, bank_lineage.current_rows(session, [stored])[stored])
        assert head is not None
        try:
            transfers._absorb_row(
                session,
                row=head,
                transfer=transfer,
                account_id=resolve(qif_name).id,
                amount=amount,
                signal="import",
                actor_token_id=actor,
            )
        except ledger_service.RowChanged as exc:
            raise LedgerError(
                f"transaction {head.id} changed during the import; run it again"
            ) from exc
    return transfer


def _promote_cleared(
    session: Session, content_hash: str, *, actor: uuid.UUID | None, fmt: str
) -> None:
    """Post the ``expected`` row ``content_hash`` names, because its file now
    marks it cleared (decision 60, #310). The side effects of posting it by
    hand: balances dirtied from its date, a ``transaction.posted`` audit row
    (with the reason and source) and event."""
    tx = session.execute(
        select(Transaction)
        .where(Transaction.content_hash == content_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if tx.status != core.Status.EXPECTED.value:
        # The plan was read in this transaction a moment ago; only a concurrent
        # writer (the matcher settling the row, a hand edit) changes it. Refuse
        # rather than post a row someone else has just decided about.
        raise LedgerError(f"transaction {tx.id} changed during the import; run it again")
    tx.status = core.Status.POSTED.value
    session.flush()
    # The file says cleared, as it does of a row that lands posted. This one
    # was posted later, so on an account no bank feeds the mark says it.
    marked = [p.account_id for p in tx.postings if clearing.kept_by_hand(p.account)]
    for account_id in marked:
        clearing.store_marks(session, account_id, [tx.stable_id], clock.ledger_today())
    # expected -> posted joins the balances (decision 38).
    balances.mark_dirty(session, tx.date)
    audit.record(
        session,
        actor_token_id=actor,
        action="transaction.posted",
        entity_type="transaction",
        entity_id=tx.id,
        before={"status": core.Status.EXPECTED.value},
        after={
            "status": core.Status.POSTED.value,
            "reason": "cleared_in_file",
            "source": f"{fmt}.import",
            **({"marked_cleared": [str(i) for i in marked]} if marked else {}),
        },
    )
    events.emit(
        session,
        type_="transaction.posted",
        entity_type="transaction",
        entity_id=tx.id,
        payload={"date": tx.date.isoformat(), "description": tx.description},
    )


# ---------------------------------------------------------------------------
# Category resolution (writes; commit path only)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    """Where one category line of a row the commit writes goes: a category
    ``path``, the uncategorized ``placeholder``, payee memory (``memory``:
    the category last chosen for the payee on the row's account, for money
    going its way), or ``unresolved`` (``path`` is then the refusal). A target
    the line's own file category decided names it (``file_category``)."""

    kind: str
    path: str | None = None
    file_category: str | None = None


def _category_targets(
    action: "_FlatCreate | _SplitCreate",
    decisions: "_Decisions",
    options: dict[str, QifAccountOptions],
    skip: frozenset[str],
    category_map: Mapping[str, str | None],
) -> list[_Target]:
    """Each category line's target, in line order: the one decision the
    commit books and the preview reports (#820). An override decides first
    (#812), then a left-out account's ``left_out_category`` (#856), then the
    placeholder, payee memory, or the file category under ``category_map``."""

    def own(file_category: str | None, amount: Decimal) -> _Target:
        if file_category is None:
            return _Target("placeholder")
        try:
            return _Target(
                "path", category_path(file_category, amount, category_map), file_category
            )
        except LedgerError as exc:
            return _Target("unresolved", str(exc), file_category)

    if isinstance(action, _SplitCreate):
        return [
            _Target("path", chosen.category)
            if (chosen := decisions.get((action.content_hash, position))) is not None
            else own(line.category, line.amount)
            for position, line in enumerate(action.lines)
        ]
    override = decisions.get((action.content_hash, 0))
    leg = action.leg
    left_out = (
        options[leg.other_name].left_out_category
        if leg is not None and leg.other_name in skip and leg.other_name in options
        else None
    )
    if override is not None or left_out is not None:
        return [_Target("path", override.category if override is not None else left_out)]
    if action.placeholder:
        return [_Target("placeholder")]
    if action.qif_category is None:
        return [_Target("memory")]
    return [own(action.qif_category, action.amount)]


def _category_for(
    session: Session,
    target: _Target,
    amount: Decimal,
    *,
    payee: str | None,
    account: Account,
    actor: uuid.UUID | None,
    created: set[str],
    cache: dict[str, Account],
) -> Account:
    """The category account of a target: found, or created along its path.
    A history names the same few hundred categories on every row, so each
    path is looked up once per import (``cache``, #810)."""
    from purser.feed.importer import category_for_new_row

    if target.kind == "unresolved":
        raise LedgerError(target.path)
    if target.kind == "placeholder":
        return _placeholder_category(session, amount)
    if target.kind == "memory":
        # Payee memory first: uncategorized only when history has no answer.
        category, _ = category_for_new_row(
            session, payee_name=payee, account=account, income=amount > 0
        )
        return category
    assert target.path is not None
    if target.path in _PLACEHOLDERS:
        # The placeholder the path names, whatever the line's sign (a "No
        # category" line's path was chosen by its sign already): never a
        # category the import created (decision 204).
        if target.path not in cache:
            cache[target.path] = _placeholder_at(session, target.path, actor)
        return cache[target.path]
    if target.path not in cache:
        cache[target.path] = _category_at(
            session, target.path, actor_token_id=actor, created=created
        )
    return cache[target.path]


def _placeholder_at(session: Session, path: str, actor: uuid.UUID | None) -> Account:
    """The uncategorized placeholder at ``path``, made with its own name
    when the ledger has none yet, audited for the importing token."""
    from purser.feed.importer import UNCATEGORIZED_INCOME

    try:
        return ledger_service.account_by_path(session, path)
    except NotFoundError:
        income = path == UNCATEGORIZED_INCOME
        return ledger_service.create_account(
            session,
            name="Uncategorized income" if income else "Uncategorized",
            type_="category_income" if income else "category_expense",
            path=path,
            actor_token_id=actor,
        )


def _category_at(
    session: Session, path: str, *, actor_token_id: uuid.UUID | None, created: set[str]
) -> Account:
    """The category at ``path``, created along its ltree path when absent."""
    try:
        return ledger_service.account_by_path(session, path)
    except NotFoundError:
        parts = path.split(".")
        parent_id: uuid.UUID | None = None
        account: Account | None = None
        for depth in range(1, len(parts) + 1):
            subpath = ".".join(parts[:depth])
            try:
                account = ledger_service.account_by_path(session, subpath)
            except NotFoundError:
                account = ledger_service.create_account(
                    session,
                    name=parts[depth - 1].replace("_", " ").title(),
                    type_="category_income" if parts[0] == "income" else "category_expense",
                    parent_id=parent_id,
                    path=subpath,
                    actor_token_id=actor_token_id,
                )
                created.add(subpath)
            parent_id = account.id
        assert account is not None
        return account


# The uncategorized placeholders, where "No category" sends a line.
_PLACEHOLDERS = frozenset({"expenses.uncategorized", "income.uncategorized"})


def category_path(
    qif_category: str, amount: Decimal, category_map: Mapping[str, str | None]
) -> str:
    """The category path a file category resolves to for a row of ``amount``:
    its ``category_map`` entry, else its own name under ``income`` (a positive
    row) or ``expenses``. Pure; the Quicken preview reports it (decision 168).
    A null entry is "No category" (decision 204): the uncategorized
    placeholder of the row's sign, with no payee memory.

    The planner passes :func:`rooted_map`, which already holds every file
    category's one path: the sign of ``amount`` decides only for a name it
    left out (one that yields no path, which then raises)."""
    if qif_category in category_map:
        mapped = category_map[qif_category]
        if mapped is None:
            from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

            return UNCATEGORIZED_INCOME if amount > 0 else UNCATEGORIZED_EXPENSE
        return mapped
    root = "income" if amount > 0 else "expenses"
    try:
        labels = [core.path_label(part) for part in qif_category.split(":")]
    except ValueError as exc:  # '-', '???', 'Food:' — a 422, not a 500 (#214)
        raise LedgerError(
            f"file category {qif_category!r} yields no path ({exc}); "
            "map it to a category path with category_map"
        ) from exc
    return ".".join([root, *labels])


def category_roots(
    lines: Iterable[tuple[str, Decimal]], kinds: Mapping[str, str]
) -> dict[str, str]:
    """The root, ``income`` or ``expenses``, of each file category, decided
    once per category (#821): the type the file gives it (``kinds``), else
    the sign of its total over ``lines`` (a total of zero or less is
    spending). A refund then lands in its purchases' category, never in a
    second category of the same name under the other root. Pure."""
    totals: dict[str, Decimal] = {}
    for category, amount in lines:
        totals[category] = totals.get(category, Decimal(0)) + amount
    return {
        category: (
            "income"
            if kinds.get(category, "income" if total > 0 else "expense") == "income"
            else "expenses"
        )
        for category, total in totals.items()
    }


def rooted_map(
    lines: Iterable[tuple[str, Decimal]],
    kinds: Mapping[str, str],
    category_map: Mapping[str, str | None] | None,
) -> dict[str, str | None]:
    """``category_map`` with every other file category of ``lines`` mapped to
    its own name under its one root (:func:`category_roots`). A name that
    yields no path is left out, so resolving it still refuses as before."""
    out: dict[str, str | None] = dict(category_map or {})
    for category, root in category_roots(lines, kinds).items():
        if category in out:
            continue
        try:
            labels = [core.path_label(part) for part in category.split(":")]
        except ValueError:
            continue
        out[category] = ".".join([root, *labels])
    return out


def file_category_lines(
    parsed: core_qif.QifFile, options: dict[str, QifAccountOptions]
) -> Iterator[tuple[str, Decimal]]:
    """Every categorized line of the file's register history, with the
    amount it books (an account's ``invert`` applied): what decides an
    unmapped category's root (#821)."""
    for name, rows in parsed.transactions.items():
        opts = _options_for(options, name)
        for t in rows:
            if t.investment or t.scheduled:
                continue
            if t.splits:
                for line in t.splits:
                    if line.transfer_account is None and line.category is not None:
                        yield line.category, _effective_amount(line.amount, opts)
            elif t.transfer_account is None and t.category is not None:
                yield t.category, _effective_amount(t.amount, opts)


def _rooted(
    parsed: core_qif.QifFile,
    options: dict[str, QifAccountOptions],
    category_map: Mapping[str, str | None] | None,
) -> dict[str, str | None]:
    return rooted_map(file_category_lines(parsed, options), parsed.category_kinds, category_map)


def _planned_categories(
    session: Session,
    actions: Sequence["_Action"],
    decisions: "_Decisions",
    category_map: Mapping[str, str | None],
    options: dict[str, QifAccountOptions],
    skip: frozenset[str],
) -> dict[str, Any]:
    """The categories the commit of this plan resolves, chosen line by line
    as the commit chooses them (#820): ``category_paths``, each file
    category's path; ``categories_created``, the paths the commit creates,
    as its own ``categories_created`` lists them; ``categories_unresolved``,
    each file category that yields no path, with the refusal the commit
    gives at its first line. Read-only."""
    paths: dict[str, str] = {}
    unresolved: dict[str, str] = {}
    targets: set[str] = set()
    for action in actions:
        if not isinstance(action, _FlatCreate | _SplitCreate):
            continue
        for target in _category_targets(action, decisions, options, skip, category_map):
            if target.kind == "unresolved":
                assert target.file_category is not None and target.path is not None
                unresolved.setdefault(target.file_category, target.path)
            elif target.kind == "path":
                assert target.path is not None
                targets.add(target.path)
                if target.file_category is not None:
                    paths[target.file_category] = target.path
    # Each target and every ancestor the commit would create along it. The
    # placeholders are found or made as for a line without a category, never
    # listed as created (decision 204).
    prefixes = {
        ".".join(parts[:depth])
        for parts in (target.split(".") for target in targets - _PLACEHOLDERS)
        for depth in range(1, len(parts) + 1)
    }
    found = _accounts_at(session, prefixes)
    return {
        "category_paths": dict(sorted(paths.items())),
        "categories_created": sorted(prefixes - set(found)),
        "categories_unresolved": [
            {"name": name, "error": error} for name, error in sorted(unresolved.items())
        ],
    }


def _placeholder_category(session: Session, amount: Decimal) -> Account:
    """The uncategorized placeholder for a split line no category names
    (decision 87) — deliberately not payee memory, which knows the payee's
    whole-row category, not this line's."""
    from purser.feed.importer import _uncategorized

    return _uncategorized(session, income=amount > 0)


# ---------------------------------------------------------------------------
# Category overrides (issue #812, decision 166)
# ---------------------------------------------------------------------------

# A category line of the plan: (row content hash, position among the row's
# category lines). A flat row is its own line 0. Row hashes are distinct within
# one plan (identical rows are numbered occurrences), so the key names one line.
# A transfer leg that lands as a one-leg flat row never answers to such a key:
# its hash can equal a row's only on that row's account and date, where the row
# is classified first and the leg then dedups against it or shares its cutoff.
_Decisions = dict[tuple[str, int], core_overrides.Override]

# The most dates an [Account] entry's report lists for its unpaired lines
# (#893); ``unpaired_lines`` counts them all.
_UNPAIRED_DATES_SHOWN = 20


def _override_matcher(
    session: Session, overrides: Sequence[core_overrides.Override] | None
) -> core_overrides.Matcher | None:
    """Check a request's ``category_overrides`` and index them; None when the
    request has none. Read-only, shared by preview and commit, so a list the
    preview accepts is one the commit accepts. Each entry is known from here
    on by its position in the list, counting from 0."""
    if not overrides:
        return None
    if len(overrides) > core_overrides.MAX_OVERRIDES:
        raise LedgerError(
            f"category_overrides takes at most {core_overrides.MAX_OVERRIDES:,} entries; "
            f"this request has {len(overrides):,}"
        )
    checked: set[str] = set()
    numbered: list[core_overrides.Override] = []
    for position, override in enumerate(overrides):
        where = f"category_overrides[{position}]"
        if not core.normalize_payee(override.text):
            raise LedgerError(
                f"{where}: payee text {override.text!r} has no letter or digit to match"
            )
        if override.file_categories is not None and not override.file_categories:
            raise LedgerError(
                f"{where}: file_categories is empty; leave it out to take every row the "
                "file has under a category"
            )
        _check_override_conditions(override, where)
        if override.balance_only and override.category != ledger_service.BALANCE_ADJUSTMENTS_PATH:
            raise LedgerError(
                f"{where}: a balance_only entry books to {ledger_service.BALANCE_ADJUSTMENTS_PATH}"
            )
        if override.category not in checked:
            _check_override_target(session, override.category, where)
            checked.add(override.category)
        numbered.append(
            override if override.index == position else replace(override, index=position)
        )
    return core_overrides.Matcher(numbered)


def _check_override_conditions(override: core_overrides.Override, where: str) -> None:
    """An entry's amount and dates (issue #892) state a range that can hold
    a line, and ``within_days`` (issue #893) belongs to an ``[Account]``
    target and stays inside the transfer windows Purser allows."""
    if override.amount_exact is not None and (
        override.amount_min is not None or override.amount_max is not None
    ):
        raise LedgerError(f"{where}: give amount_exact, or amount_min and amount_max, not both")
    if (
        override.amount_min is not None
        and override.amount_max is not None
        and override.amount_min > override.amount_max
    ):
        raise LedgerError(
            f"{where}: amount_min {override.amount_min} is above amount_max "
            f"{override.amount_max}; amounts are signed, money out is negative"
        )
    if (
        override.effective_from is not None
        and override.effective_to is not None
        and override.effective_from > override.effective_to
    ):
        raise LedgerError(
            f"{where}: effective_from {override.effective_from} is after effective_to "
            f"{override.effective_to}"
        )
    if override.within_days is not None:
        if account_target(override.category) is None:
            raise LedgerError(
                f"{where}: within_days applies only to an [account] target, which pairs the "
                "two sides of a transfer"
            )
        if not 0 <= override.within_days <= core_overrides.MAX_WITHIN_DAYS:
            raise LedgerError(
                f"{where}: within_days must be between 0 and {core_overrides.MAX_WITHIN_DAYS}"
            )


# How a refusal of an ``equity`` target points at the way that does exist.
_BALANCE_ONLY_HINT = (
    "; a line that only sets or corrects a balance goes to the balance-adjustments category "
    f"{ledger_service.BALANCE_ADJUSTMENTS_PATH}, outside spending and income: name its file "
    "category in balance_only_categories, or give the override balance_only"
)


def _check_override_target(
    session: Session,
    path: str,
    where: str,
    *,
    found: Mapping[str, Account] | None = None,
) -> None:
    """An override's target is a category that exists, or one the commit can
    create the way it creates a mapped category (under income or expenses).
    A path under ``equity`` is refused with the way to book a line there
    (#983: ``balance_only``). ``found`` holds the accounts at the paths a
    caller looked up together beforehand (a path it lacks does not exist)."""
    hint = _BALANCE_ONLY_HINT if ledger_service.in_system_subtree(path) else ""
    if path.startswith("["):
        if account_target(path) is None:
            raise LedgerError(
                f"{where}: {path!r} is not an [account] target: put the file account's name "
                "between the brackets, as in [Example Card]"
            )
        return  # a file account, checked against the file (_check_account_targets)
    try:
        if found is None:
            target = ledger_service.account_by_path(session, path)
        else:
            ledger_service.check_path(path)
            if path not in found:
                raise NotFoundError(f"account path {path!r} not found")
            target = found[path]
    except NotFoundError:
        if path.split(".")[0] not in ("income", "expenses"):
            raise LedgerError(
                f"{where}: category {path!r} does not exist, and a new category is "
                f"created only under income or expenses{hint}"
            ) from None
        return
    except LedgerError as exc:  # a malformed path
        raise LedgerError(f"{where}: {exc}") from exc
    if not target.is_virtual:
        raise LedgerError(f"{where}: {target.path} is an account, not a category")
    try:
        ledger_service.refuse_system_account(target)
    except LedgerError as exc:
        raise LedgerError(f"{where}: {exc}{hint}") from exc


def _accounts_at(session: Session, paths: Collection[str]) -> dict[str, Account]:
    """The accounts at these paths, in one query (#1006): a path that is not
    a well-formed ltree path is left out, as one that does not exist."""
    valid: list[str] = []
    for path in paths:
        try:
            ledger_service.check_path(path)
        except LedgerError:
            continue
        valid.append(path)
    if not valid:
        return {}
    # One array parameter, never an IN list of one parameter per path.
    wanted = sql_cast(literal(valid, ARRAY(TEXT)), ARRAY(LtreeType()))
    return {
        account.path: account
        for account in session.execute(
            select(Account).where(Account.path == any_(wanted))
        ).scalars()
    }


def category_map_errors(session: Session, category_map: Mapping[str, str | None]) -> dict[str, str]:
    """Why each ``category_map`` target the commit would refuse is refused
    (#984), by file category: one that is not a category (an account, a
    system account under ``equity``, a malformed path), or one that does not
    exist outside ``income`` and ``expenses``. The same check as an
    override's target, an ``[account]`` excepted. Read-only.

    A map larger than a file may name categories is refused first, and the
    distinct targets are looked up in one query (#1006): one lookup per
    target let a read-scoped preview run a query per entry, without limit."""
    check_request_accounts(None, category_map=category_map)
    targets = {path.strip() for path in category_map.values() if path is not None}
    found = _accounts_at(session, [t for t in targets if not t.startswith("[")])
    errors: dict[str, str] = {}
    checked: dict[str, str | None] = {}
    for name, path in category_map.items():
        if path is None:
            continue  # "No category": the placeholder, always bookable
        where = f"category_map[{name!r}]"
        target = path.strip()
        if target not in checked:
            try:
                if target.startswith("["):
                    raise LedgerError(
                        f"{target!r} is an account; category_map takes a category path (an "
                        "override's [account] target sends unlinked lines to an account)"
                    )
                _check_override_target(session, target, "", found=found)
                checked[target] = None
            except LedgerError as exc:
                checked[target] = str(exc).removeprefix(": ")
        if checked[target] is not None:
            errors[name] = f"{where}: {checked[target]}"
    return errors


def check_category_map(session: Session, category_map: Mapping[str, str | None]) -> None:
    """Refuse, before any work, a ``category_map`` the commit could not book
    (#984): the preview reports the same refusal per category, and the
    commit no longer finds it minutes in, at the first row it books."""
    errors = category_map_errors(session, category_map)
    if errors:
        first = next(iter(errors.values()))
        more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
        raise LedgerError(f"{first}{more}")


def check_balance_only(
    names: Collection[str] | None, category_map: Mapping[str, str | None] | None = None
) -> frozenset[str]:
    """The request's ``balance_only_categories`` (#983), checked: names of
    file categories, at most as many as a file may name, none empty and none
    also in ``category_map`` (a line goes one way). Every route calls it
    first, so an oversized ``category_map`` is refused here too (#1006)."""
    check_request_accounts(None, category_map=category_map)
    given = list(names or [])
    if len(given) > core_qif.MAX_FILE_CATEGORIES:
        raise LedgerError(
            f"balance_only_categories takes at most {core_qif.MAX_FILE_CATEGORIES:,} names; "
            f"this request has {len(given):,}"
        )
    if any(not name.strip() for name in given):
        raise LedgerError("balance_only_categories: a name is empty")
    both = sorted(set(given) & set(category_map or {}))
    if both:
        raise LedgerError(
            f"{both[0]!r} is in both category_map and balance_only_categories: a file "
            "category's lines go to a category or are balance-only entries, not both"
        )
    return frozenset(given)


def balance_map(
    category_map: Mapping[str, str | None] | None, balance_names: frozenset[str]
) -> dict[str, str | None]:
    """``category_map`` with each balance-only file category (#983) mapped
    to the balance-adjustments category: a name in
    ``balance_only_categories`` is that ``category_map`` entry, spelled so
    the request says what it means."""
    return {
        **(category_map or {}),
        **dict.fromkeys(balance_names, ledger_service.BALANCE_ADJUSTMENTS_PATH),
    }


def account_target(category: str) -> str | None:
    """The file account an override's ``[Account]`` target names (issue
    #855), or None when the target is a category path."""
    if category.startswith("[") and category.endswith("]") and category[1:-1].strip():
        return category[1:-1]
    return None


def _check_account_targets(matcher: core_overrides.Matcher | None, known: set[str]) -> None:
    """Every ``[Account]`` target names a file account the request knows: one
    with rows in the file, mapped, created or left out. One left out takes
    the rows as one-leg rows on the imported side, as for any transfer."""
    if matcher is None:
        return
    for override in matcher.overrides:
        target = account_target(override.category)
        if target is not None and target not in known:
            raise LedgerError(
                f"category_overrides[{override.index}]: [{target}] names no account of the "
                "file: an [account] target is a file account's name, as account_map spells it"
            )


def _check_left_out_categories(session: Session, options: dict[str, QifAccountOptions]) -> None:
    """A ``left_out_category`` (issue #856) is a category that exists, or one
    the commit can create under income or expenses: the same check as an
    override's target, an ``[account]`` excepted."""
    for name, opts in options.items():
        path = opts.left_out_category
        if path is None:
            continue
        where = f"account_options[{name!r}].left_out_category"
        if path.startswith("["):
            raise LedgerError(f"{where}: {path!r} is an account; name a category path")
        _check_override_target(session, path, where)


def _override_decisions(
    collected: _Collected, matcher: core_overrides.Matcher | None
) -> _Decisions:
    """The override that decides each category line of the plan. Pure.

    Only the lines a file category could decide are asked about: a flat row
    (one line: its own file category, or none), and each category line of a
    split row, the placeholder line for an unexplained remainder included (no
    file category). Transfer legs, the lines carved out of split rows as
    transfers and opening balances are never asked about, so no override can
    reach them.

    Every row of the plan is decided, whether or not this run writes it: the
    report counts the matches an earlier import already holds, which stay as
    they are."""
    decisions: _Decisions = {}
    if matcher is None:
        return decisions
    for item in collected.row_items:
        for position, (file_category, amount) in enumerate(_category_lines(item)):
            override = matcher.decide(
                file_account=item.qif_name,
                payee=item.payee,
                amount=amount,
                date=item.date,
                file_category=file_category,
            )
            # An [Account] target is not a category: it acted in _collect, on
            # the lines it could send to an account (issue #855); a line it
            # matches here (one in that account's own register) keeps its own.
            if override is not None and account_target(override.category) is None:
                decisions[(item.content_hash, position)] = override
    return decisions


def _category_lines(item: _RowItem) -> list[tuple[str | None, Decimal]]:
    """A row's category lines as (file category, signed amount), in the order
    the commit books them. An opening balance has none."""
    if item.kind == "opening":
        return []
    if item.kind == "split":
        return [(line.category, line.amount) for line in item.lines]
    return [(item.qif_category, item.amount)]


@dataclass
class _Tally:
    lines: int = 0
    amount: Decimal = Decimal(0)

    def add(self, amount: Decimal) -> None:
        self.lines += 1
        self.amount += amount

    def as_dict(self) -> dict[str, Any]:
        return {"lines": self.lines, "amount": str(self.amount)}


def _by_name(name: str | None) -> tuple[bool, str]:
    """Sort key for file categories: names in order, "no category" last."""
    return (name is None, name or "")


def _override_report(
    collected: _Collected,
    actions: list[_Action],
    decisions: _Decisions,
    matcher: core_overrides.Matcher | None,
    balance_names: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """What the overrides do to this plan, for the preview and the commit.

    ``category_overrides``: per override, by its position in the request,
    the rows and lines it decides among those this run writes, their total,
    and the file categories they come from; beside them the matching rows an
    earlier import already holds (``already_imported``: left as they are,
    their identity is the file's content) and those a cutoff leaves out.
    Per override too, over every line of the file, ``left_out_by_amount`` and
    ``left_out_by_dates``: the lines its payee, file account, direction and
    file categories take that its amount or its dates leave out (#892); and,
    for an ``[Account]`` target, of the lines it sends that this run writes,
    ``paired_lines`` (joined by the other register's side, at most
    ``most_days_apart`` days away) and ``unpaired_lines`` (booked as a whole
    transfer alone: the other register has no side within ``within_days``),
    with ``unpaired_dates`` (#893).
    ``category_overrides_unmatched``: the overrides that match no line of the
    file at all, and ``category_overrides_unmatched_detail`` why (#854).
    ``category_summary``: per file category, the lines this run writes
    (``before``), how many of them keep the file's category (``after``) and
    where the others go (``moved``, an ``[Account]`` target included).

    Both callers pass the plan they execute, so the preview's numbers are
    the commit's. No payee appears here: an override is named by position."""
    written = {a.content_hash for a in actions if isinstance(a, _FlatCreate | _SplitCreate)}
    overrides = matcher.overrides if matcher is not None else ()
    decided = [_Tally() for _ in overrides]
    sources: list[dict[str | None, _Tally]] = [{} for _ in overrides]
    rows: list[set[str]] = [set() for _ in overrides]
    already: list[set[str]] = [set() for _ in overrides]
    outside: list[set[str]] = [set() for _ in overrides]
    before: dict[str | None, _Tally] = {}
    kept: dict[str | None, _Tally] = {}
    moved: dict[str | None, dict[str, _Tally]] = {}
    by_amount = [0 for _ in overrides]
    by_dates = [0 for _ in overrides]
    paired = [0 for _ in overrides]
    days_apart = [0 for _ in overrides]
    unpaired: list[list[date_type]] = [[] for _ in overrides]

    def near_misses(
        name: str, payee: str | None, amount: Decimal, when: date_type, category: str | None
    ) -> None:
        if matcher is None:
            return
        for override, amount_out, dates_out in matcher.misses(
            file_account=name, payee=payee, amount=amount, date=when, file_category=category
        ):
            by_amount[override.index] += amount_out
            by_dates[override.index] += dates_out

    for item in collected.row_items:
        lands = item.content_hash in written
        for position, (file_category, amount) in enumerate(_category_lines(item)):
            near_misses(item.qif_name, item.payee, amount, item.date, file_category)
            override = decisions.get((item.content_hash, position))
            # Where the line goes: an override's target, else the balance-
            # adjustments category for a name in balance_only_categories
            # (#983), else the file's own category.
            target = (
                override.category
                if override is not None
                else ledger_service.BALANCE_ADJUSTMENTS_PATH
                if file_category is not None and file_category in balance_names
                else None
            )
            if lands:
                before.setdefault(file_category, _Tally()).add(amount)
                if target is None:
                    kept.setdefault(file_category, _Tally()).add(amount)
                else:
                    targets = moved.setdefault(file_category, {})
                    targets.setdefault(target, _Tally()).add(amount)
            if override is None:
                continue
            if lands:
                decided[override.index].add(amount)
                sources[override.index].setdefault(file_category, _Tally()).add(amount)
                rows[override.index].add(item.content_hash)
            elif item.cutoff_ok:
                already[override.index].add(item.content_hash)
            else:
                outside[override.index].add(item.content_hash)

    # Lines an [Account] target sent to an account (issue #855) are transfer
    # legs: written when their transfer, or their one-leg row, is. A transfer
    # completed from a row an earlier import holds (#849) writes the other
    # legs; the held row's line counts as already imported.
    transfers = {a.content_hash for a in actions if isinstance(a, _TransferCreate)}
    transfers |= {a.transfer.content_hash for a in actions if isinstance(a, _Complete)}
    held = {
        (name, content_hash)
        for a in actions
        if isinstance(a, _Complete)
        for name, content_hash, _ in a.one_legs
    }
    one_leg = {id(a.leg) for a in actions if isinstance(a, _FlatCreate) and a.leg is not None}
    for group in collected.groups:
        for leg in group.legs:
            if leg.override is None:
                continue
            near_misses(leg.qif_name, leg.payee, leg.amount, leg.date, leg.file_category)
            index, row = leg.override, leg.row_hash or leg.flat_hash
            if (leg.qif_name, leg.flat_hash) in held:
                already[index].add(row)
            elif group.transfer_hash in transfers or id(leg) in one_leg:
                if group.transfer_hash in transfers:
                    mates = [m for m in group.legs if m.qif_name != leg.qif_name]
                    if mates:
                        paired[index] += 1
                        apart = max(abs((m.date - leg.date).days) for m in mates)
                        days_apart[index] = max(days_apart[index], apart)
                    else:
                        unpaired[index].append(leg.date)
                target = overrides[index].category
                before.setdefault(leg.file_category, _Tally()).add(leg.amount)
                moved.setdefault(leg.file_category, {}).setdefault(target, _Tally()).add(leg.amount)
                decided[index].add(leg.amount)
                sources[index].setdefault(leg.file_category, _Tally()).add(leg.amount)
                rows[index].add(row)
            elif leg.self_older:
                already[index].add(row)
            else:
                outside[index].add(row)

    unmatched = [
        o for o in overrides if not (rows[o.index] or already[o.index] or outside[o.index])
    ]
    payees = {core.normalize_payee(item.payee or "") for item in collected.row_items} - {""}
    text_counts = (
        matcher.text_counts(payees, [o.index for o in unmatched]) if matcher is not None else {}
    )
    return {
        "category_overrides": [
            {
                "index": o.index,
                "category": o.category,
                "rows": len(rows[o.index]),
                **decided[o.index].as_dict(),
                "from_categories": [
                    {"file_category": name, **tally.as_dict()}
                    for name, tally in sorted(
                        sources[o.index].items(), key=lambda kv: _by_name(kv[0])
                    )
                ],
                "already_imported": len(already[o.index]),
                "skipped_cutoff": len(outside[o.index]),
                "left_out_by_amount": by_amount[o.index],
                "left_out_by_dates": by_dates[o.index],
                **(
                    {
                        "within_days": o.window,
                        "paired_lines": paired[o.index],
                        "most_days_apart": days_apart[o.index],
                        "unpaired_lines": len(unpaired[o.index]),
                        "unpaired_dates": [
                            when.isoformat()
                            for when in sorted(unpaired[o.index])[:_UNPAIRED_DATES_SHOWN]
                        ],
                    }
                    if account_target(o.category) is not None
                    else {}
                ),
            }
            for o in overrides
        ],
        "category_overrides_unmatched": [o.index for o in unmatched],
        "category_overrides_unmatched_detail": [
            _unmatched_detail(o, text_counts[o.index], by_amount[o.index], by_dates[o.index])
            for o in unmatched
        ],
        "category_summary": [
            {
                "file_category": name,
                "before": before[name].as_dict(),
                "after": kept.get(name, _Tally()).as_dict(),
                "moved": [
                    {"category": path, **tally.as_dict()}
                    for path, tally in sorted(moved.get(name, {}).items())
                ],
            }
            for name in sorted(before, key=_by_name)
        ],
    }


# The most single lines, and pairs of opposite lines, the balance-only report
# lists (#983); the per-account and year rows cover every line.
_BALANCE_LARGEST = 20
_BALANCE_PAIRS = 20
# The most rows ``balance_only`` lists, one per file account, year and file
# category (#1006): real files have hundreds; a file whose lines each have
# their own account and year made a list as long as its lines, whose answer
# outgrew the audit row at a gigabyte of memory.
MAX_BALANCE_ONLY_ROWS = 20_000


def check_balance_only_rows(count: int) -> None:
    """Refuse a request whose ``balance_only`` report would list more than
    ``MAX_BALANCE_ONLY_ROWS`` rows, before any row is written."""
    if count > MAX_BALANCE_ONLY_ROWS:
        raise LedgerError(
            f"this request books balance-only lines under {count:,} combinations of file "
            f"account, year and file category; one import reports at most "
            f"{MAX_BALANCE_ONLY_ROWS:,}. Name fewer categories in balance_only_categories, "
            "or import the file in parts"
        )


# How many days apart two opposite lines on two accounts may be dated and
# still be listed as a possible transfer between them.
_BALANCE_PAIR_DAYS = 7


def _balance_only_report(
    collected: _Collected,
    actions: list[_Action],
    decisions: _Decisions,
    category_map: Mapping[str, str | None],
    names: frozenset[str],
) -> dict[str, Any]:
    """What this run books to the balance-adjustments category, out of
    spending and income (#983), for the preview and the commit alike.

    A category line goes there when the override that decides it names the
    category (``balance_only``), or, with none deciding it, when its file
    category maps there (``balance_only_categories``, or ``category_map``).

    ``balance_only``: per file account, year and file category, the lines
    and their total this run books (``lines``, ``amount``) and those an
    earlier import already holds, which stay where they were booked
    (``already_imported``). ``balance_only_largest``: the largest such lines
    this run books, by size. ``balance_only_pairs``: two lines this run books
    on two accounts, each balance-only or without a category, of opposite
    amounts dated at most a week apart: often a transfer between the two
    accounts the source never linked, which is worth fixing at the source
    (or with an ``[Account]`` override) rather than leaving as two balance
    adjustments. ``balance_only_unused``: the request's names no line of the
    file carries. No payee is named (§9)."""
    target = ledger_service.BALANCE_ADJUSTMENTS_PATH
    written = {a.content_hash for a in actions if isinstance(a, _FlatCreate | _SplitCreate)}
    booked: dict[tuple[str, int, str | None], _Tally] = {}
    held: dict[tuple[str, int, str | None], _Tally] = {}
    used: set[str] = set()
    lines: list[tuple[str, date_type, Decimal, str | None]] = []
    loose: list[tuple[str, date_type, Decimal, str | None]] = []

    def goes_there(
        override: core_overrides.Override | None, category: str | None, amount: Decimal
    ) -> bool:
        if override is not None:
            return override.category == target
        if category is None:
            return False
        try:
            # The map itself, never a copy per line (#1006).
            return category_path(category, amount, category_map) == target
        except LedgerError:
            return False

    for item in collected.row_items:
        lands = item.content_hash in written
        for position, (file_category, amount) in enumerate(_category_lines(item)):
            if file_category is not None:
                used.add(file_category)
            override = decisions.get((item.content_hash, position))
            if not goes_there(override, file_category, amount):
                if lands and file_category is None and override is None:
                    loose.append((item.qif_name, item.date, amount, None))
                continue
            key = (item.qif_name, item.date.year, file_category)
            if lands:
                booked.setdefault(key, _Tally()).add(amount)
                lines.append((item.qif_name, item.date, amount, file_category))
            elif item.cutoff_ok:
                held.setdefault(key, _Tally()).add(amount)
    for group in collected.groups:
        for leg in group.legs:
            if leg.file_category is not None:
                used.add(leg.file_category)

    def shape(line: tuple[str, date_type, Decimal, str | None]) -> dict[str, Any]:
        name, when, amount, category = line
        return {
            "file_account": name,
            "date": when.isoformat(),
            "amount": str(amount),
            "file_category": category,
        }

    largest = sorted(lines, key=lambda x: (-abs(x[2]), x[1], x[0]))[:_BALANCE_LARGEST]
    pairs = _balance_only_pairs(lines, loose)
    every = set(booked) | set(held)
    check_balance_only_rows(len(every))
    keys = sorted(every, key=lambda k: (k[0], k[1], k[2] is None, k[2] or ""))
    return {
        "balance_only": [
            {
                "file_account": name,
                "year": year,
                "file_category": category,
                **booked.get((name, year, category), _Tally()).as_dict(),
                "already_imported": held.get((name, year, category), _Tally()).as_dict(),
            }
            for name, year, category in keys
        ],
        "balance_only_largest": [shape(line) for line in largest],
        "balance_only_pairs": [
            {"days_apart": apart, "out": shape(a), "in": shape(b)}
            for apart, a, b in pairs[:_BALANCE_PAIRS]
        ],
        "balance_only_unused": sorted(names - used),
    }


_BalanceLine = tuple[str, date_type, Decimal, str | None]


def _balance_only_pairs(
    lines: list[_BalanceLine], loose: list[_BalanceLine]
) -> list[tuple[int, _BalanceLine, _BalanceLine]]:
    """``balance_only_pairs`` before the cut, as ``(days_apart, out, in)``:
    per absolute amount, each outgoing line in (date, file account) order
    takes the incoming line on another account nearest its date, at most
    ``_BALANCE_PAIR_DAYS`` away (the earlier date when two are as near, then
    (date, file account) order), and the two are listed when either is a
    balance-only line (``lines``; ``loose`` are the lines without a
    category); each incoming line is listed once. Nearest first by the
    outgoing line's date.

    Indexed by amount and day (#1006): the scan it replaced compared every
    outgoing line with every incoming line of its amount, on every preview,
    because ``loose`` is never empty for a file with uncategorized rows.
    The pairs are the scan's, in its order (``tests/test_import_balance_
    pairs.py`` keeps the scan as the oracle). With no balance-only line
    nothing can be listed, so nothing is paired."""
    if not lines:
        return []

    # Keyed by the amount as text (core.numkey): amounts a file chose to
    # share one hash made a Decimal key quadratic again (#1006, review).
    def keyed(line: _BalanceLine) -> tuple[str, date_type, str, str | None]:
        return (line[0], line[1], number_key(line[2]), line[3])

    booked = {keyed(line) for line in lines}  # by value, as the scan's ``in lines``
    by_size: dict[str, list[_BalanceLine]] = {}
    for line in [*lines, *loose]:
        by_size.setdefault(number_key(abs(line[2])), []).append(line)
    pairs: list[tuple[int, _BalanceLine, _BalanceLine]] = []
    for group_lines in by_size.values():
        if not any(keyed(line) in booked for line in group_lines):
            continue  # no pair of this amount can be listed
        out = sorted((x for x in group_lines if x[2] < 0), key=lambda x: (x[1], x[0]))
        into = sorted((x for x in group_lines if x[2] > 0), key=lambda x: (x[1], x[0]))
        if not out or not into:
            continue
        # Within a day ``into`` is in file account order, so each account's
        # lines on a day are one run, which a query skips in one step.
        index = NearestByDay(((0, b[1], b) for b in into), group=lambda b: b[0])
        for a in out:
            found = index.nearest(0, a[1], _BALANCE_PAIR_DAYS, avoid=a[0])
            if found is not None and (keyed(a) in booked or keyed(found.item) in booked):
                found.take()
                pairs.append((found.apart, a, found.item))
    pairs.sort(key=lambda x: (x[1][1], x[0], x[1][0]))
    return pairs


def _unmatched_detail(
    override: core_overrides.Override,
    counts: tuple[int, int, int],
    by_amount: int = 0,
    by_dates: int = 0,
) -> dict[str, Any]:
    """Why an override matched nothing (issue #854), counted over the file's
    distinct payees as matching compares them (``normalize_payee``): how many
    its text matches (then its other conditions left out every line), and
    how many start with or contain its text as plain characters, which tells
    a miss at a word boundary from a typo. Payee matching keeps stopping at
    word boundaries (decision 46); this only says so. No payee is named.
    ``by_amount`` and ``by_dates`` are the lines its other conditions take
    that its amount or its dates leave out (#892): the hint names those
    when there are any. ``counts`` are the three payee counts, from
    ``Matcher.text_counts`` (#970: one pass over the payees for every
    entry, not one per entry)."""
    matching, starting, containing = counts
    if matching and (by_amount or by_dates):
        parts = [
            f"its {what} leave{'s' if what == 'amount' else ''} out {count}"
            for what, count in (("amount", by_amount), ("dates", by_dates))
            if count
        ]
        hint = (
            f"the payee text matches {matching} payee(s); of their lines that file_account, "
            f"direction and file_categories take, {' and '.join(parts)}: amounts are the "
            "line's own, signed after invert (money out is negative), and both dates are "
            "included"
        )
    elif matching:
        hint = (
            f"the payee text matches {matching} payee(s), but file_account, direction or "
            "file_categories leave out every line they have"
        )
    elif containing:
        hint = (
            f"{starting} payee(s) start with this text and {containing} contain it, but not "
            "at a word boundary: matching compares whole words, so finish the last word or "
            "end the text where a word ends"
        )
    else:
        hint = "no payee of the file contains this text: check its spelling"
    return {
        "index": override.index,
        "payees_matching_text": matching,
        "payees_starting_with": starting,
        "payees_containing": containing,
        "left_out_by_amount": by_amount,
        "left_out_by_dates": by_dates,
        "hint": hint,
    }


def _override_shape(override: core_overrides.Override) -> dict[str, Any]:
    """An override as the audit trail keeps it: the request's entry, with its
    position, so a row's provenance can be read without the request."""
    shape: dict[str, Any] = {
        "index": override.index,
        "payee": {"mode": override.mode.value, "text": override.text},
        "category": override.category,
    }
    if override.file_account is not None:
        shape["file_account"] = override.file_account
    if override.direction is not None:
        shape["direction"] = override.direction.value
    if override.file_categories is not None:
        shape["file_categories"] = sorted(override.file_categories, key=_by_name)
    for name in ("amount_exact", "amount_min", "amount_max"):
        if (value := getattr(override, name)) is not None:
            shape[name] = str(value)
    for name in ("effective_from", "effective_to"):
        if (value := getattr(override, name)) is not None:
            shape[name] = value.isoformat()
    if override.within_days is not None:
        shape["within_days"] = override.within_days
    if override.note:
        shape["note"] = override.note
    return shape


def _override_audit(
    report: dict[str, Any], matcher: core_overrides.Matcher | None
) -> dict[str, Any]:
    """The batch audit entry's account of the overrides: each one that
    decided a row this import wrote, as the request gave it, with its counts;
    how many the request carried; and the positions that matched nothing."""
    if matcher is None:
        return {}
    by_index = {o.index: o for o in matcher.overrides}
    return {
        "category_overrides": [
            {**_override_shape(by_index[entry["index"]]), **entry}
            for entry in report["category_overrides"]
            if entry["rows"]
        ],
        "category_overrides_given": len(matcher.overrides),
        "category_overrides_unmatched": report["category_overrides_unmatched"],
    }


def _record_override(
    session: Session,
    tx: Transaction,
    *,
    actor: uuid.UUID | None,
    fmt: str,
    split: bool,
    decided: list[tuple[int, str | None, core_overrides.Override]],
) -> None:
    """A row's own provenance: its category, or the category of some of its
    lines, came from an import override, and which one. ``decided`` holds
    (line position, file category, override); the category is the override's.

    Its own audit action, not ``transaction.categorize``: that one marks a
    category automation chose, which a rule's apply-history may replace
    without being asked (decision 46). An override is the person's decision
    about their file, like the file's own category, and is kept the same way."""
    entries = [
        {
            "category": override.category,
            "file_category": file_category,
            "override": _override_shape(override),
        }
        for _, file_category, override in decided
    ]
    after: dict[str, Any] = {"source": "import_override", "stage": "import", "format": fmt}
    if split:
        after["lines"] = [
            {"line": position, **entry}
            for (position, *_), entry in zip(decided, entries, strict=True)
        ]
    else:
        after.update(entries[0])
    audit.record(
        session,
        actor_token_id=actor,
        action="transaction.import_override",
        entity_type="transaction",
        entity_id=tx.id,
        after=after,
    )
