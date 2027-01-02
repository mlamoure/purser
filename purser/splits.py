"""Editable split transactions — category and ``[Account]`` lines, the Quicken
model (issue #590, DESIGN §3.3, decision 118; amends 87, generalizes 62).

A split is the row being split — its real leg keeps the bank's exact amount —
plus two or more lines. Each line is a category or another open real account
(``[Account]``); the lines sum to the row's amount in the flat form's sign, and
each line books its negation: to the category, or as a leg on that account.
Zero-sum by construction (``core.expand_split``). The row carries the split
marker (``transactions.split_account_id`` = its own account), so a split is
never a transfer, whatever its postings look like.

An ``[Account]`` line may be **backed** by that account's own bank rows: they
are merged into the split with lineage, exactly as a confirmed transfer merges
its originals (void, ``superseded_by`` → the split), so the money is counted
once; several rows may back one line (a 401(k) feed that sends one row per
fund). An unbacked leg is Purser's own. Un-split resurrects every backing row
as a clone carrying its prior status and its content hash, as unlink does.

Writes are explicit (write scope, audited ``transaction.split`` /
``transaction.unsplit``, evented). A posted row is split, re-split and
un-split through reversal + replacement (the content hash stays on the
corrected original, so re-import adds nothing); a manual pending row in place.
A bank pending is refused until it posts: the bank's posted row replaces it.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, selectinload

from purser import audit, balances, events, hand_entries, matching, tags, voids
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import rules as rules_service
from purser import suggestions as suggestions_service
from purser.admin import security
from purser.core import ledger as core
from purser.db import id_in
from purser.feed.reconcile import PENDING_MATCH_WINDOW_DAYS
from purser.ledger import LedgerError
from purser.ledger.accounts import _assert_accounts_open
from purser.ledger.errors import closed_account
from purser.models import (
    Account,
    ApiToken,
    Event,
    Posting,
    PostingTag,
    Suggestion,
    Transaction,
)

# Backing candidates for an [Account] line are listed this many days either
# side of the split row's date — the window the feed's own pending→posted
# pairing uses (``feed.reconcile``), so a contribution the payroll and the
# 401(k) feed date a few days apart is found.
BACKING_WINDOW_DAYS = PENDING_MATCH_WINDOW_DAYS
CANDIDATES_MAX = 20
# One request's bounds, for every surface that splits (REST, MCP, a split
# suggestion's edited lines; #648 L2): each line costs account lookups and
# each backing row a lock, so a request stays well inside what one call
# should hold.
MAX_LINES = 50
MAX_MEMO_CHARS = 500
MAX_BACKING_ROWS = 50  # named across all of a split's lines

EVENT_SPLIT = "transaction.split"
EVENT_UNSPLIT = "transaction.unsplit"
EVENT_BACKING_POSTED = "transaction.split_backing_posted"
# A bank row attached to an unbacked [Account] line without rewriting the
# split, and one detached from it again (#627, decision 180).
EVENT_BACKING_ADDED = "transaction.split_backing_added"
EVENT_BACKING_REMOVED = "transaction.split_backing_removed"
_BACKING_EVENTS = (EVENT_SPLIT, EVENT_BACKING_POSTED, EVENT_BACKING_ADDED, EVENT_BACKING_REMOVED)

# LOCK ORDER (#1042 A10, folding #969; was #627's split-then-rows order):
# every writer of a split's lines and of what settles them takes, in this
# order, (1) the accounts the split's [Account] lines book to, in id order
# (``_lock_destinations``; a merge locks its destination account), (2) the
# split rows, in id order, (3) the bank rows, in id order, (4) a
# split_backing card, read afresh under its lock. The import holds its
# accounts for the whole fetch (decision 88), so its automatic match and its
# pending carry (``merges.carry_pending_records``) never wait for a split a
# person holds while that person waits for the account: the person waits
# for the account first. The automatic passes take each lock with SKIP
# LOCKED and never wait for a person.


class SplitError(LedgerError):
    """A split request the ledger refuses (a 422)."""


@dataclass(frozen=True)
class LineInput:
    """One requested line: ``target`` is a category path or id, or an
    ``[account path or id]``; ``amount`` is the line's share of the row's
    amount in the flat form's sign; ``backing_ids`` name bank rows on an
    ``[Account]`` line's account that back its leg."""

    target: str
    amount: Decimal
    memo: str | None = None
    backing_ids: tuple[uuid.UUID, ...] = ()
    backing_supplied: bool = False
    takes_difference: bool = False
    settled: bool = False
    from_loan_terms: bool = False  # Accepted by schedule inputs only.
    # The line's tags by id; None keeps those of the line it replaces.
    tags: tuple[uuid.UUID, ...] | None = None


def check_limits(lines: list[LineInput]) -> None:
    """Refuse a request past :data:`MAX_LINES` lines, a memo past
    :data:`MAX_MEMO_CHARS` characters or more than :data:`MAX_BACKING_ROWS`
    backing rows, before anything is read or locked."""
    if len(lines) > MAX_LINES:
        raise SplitError(f"a split takes at most {MAX_LINES} lines, not {len(lines)}")
    for i, line in enumerate(lines, start=1):
        if line.memo is not None and len(line.memo) > MAX_MEMO_CHARS:
            raise SplitError(f"line {i}: a memo is at most {MAX_MEMO_CHARS} characters")
    backing = sum(len(line.backing_ids) for line in lines)
    if backing > MAX_BACKING_ROWS:
        raise SplitError(
            f"a split names at most {MAX_BACKING_ROWS} bank transactions across its lines, "
            f"not {backing}"
        )


@dataclass
class _Line:
    account: Account
    is_account: bool
    amount: Decimal
    memo: str | None
    backers: list[Transaction] = field(default_factory=list)
    takes_difference: bool = False
    tags: tuple[uuid.UUID, ...] = ()

    @property
    def leg(self) -> Decimal:
        """The posting this line books: the negation of its share."""
        return -self.amount

    @property
    def target(self) -> str:
        return f"[{self.account.path}]" if self.is_account else str(self.account.path)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _load(session: Session, tx_id: uuid.UUID) -> Transaction:
    return matching._load_tx(session, tx_id)


def is_split(tx: Transaction) -> bool:
    return tx.split_account_id is not None


def own_leg(tx: Transaction) -> Posting | None:
    """The split account's leg (a split), or the only real leg of a row with
    exactly one real and one category leg (a flat row); None otherwise."""
    if tx.split_account_id is not None:
        return next(
            (
                p
                for p in tx.postings
                if p.account_id == tx.split_account_id and not p.account.is_virtual
            ),
            None,
        )
    real = [p for p in tx.postings if not p.account.is_virtual]
    virtual = [p for p in tx.postings if p.account.is_virtual]
    if len(real) == 1 and len(virtual) == 1:
        return real[0]
    return None


def current_backers(session: Session, tx: Transaction) -> list[Transaction]:
    """The bank rows merged into split ``tx`` (void, ``superseded_by`` → it),
    never an expected it settles (``transfers.linked_original_clause``)."""
    return current_backers_many(session, [tx])[tx.id]


def current_backers_many(
    session: Session, txs: list[Transaction]
) -> dict[uuid.UUID, list[Transaction]]:
    """``current_backers`` for many splits in one read (#1434)."""
    from purser import transfers  # function-local: transfers imports matching

    out: dict[uuid.UUID, list[Transaction]] = {tx.id: [] for tx in txs}
    ids = [tx.id for tx in txs if tx.split_account_id is not None]
    if not ids:
        return out
    for row in session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            id_in(Transaction.superseded_by, ids),
            Transaction.status == "void",
            transfers.linked_original_clause(),
        )
        .order_by(Transaction.date, Transaction.created_at, Transaction.id)
    ).scalars():
        assert row.superseded_by is not None
        out[row.superseded_by].append(row)
    return out


def carry_folded(session: Session, rows: Collection[Transaction], head: Transaction) -> None:
    """Move bank rows folded into a transfer or a split (void,
    ``superseded_by`` it) to ``head``, the row that replaced it."""
    for row in rows:
        row.superseded_by = head.id
    session.flush()


def _split_events(session: Session, head_id: uuid.UUID) -> list[Event]:
    """The split's events in the order they were written: ``seq`` orders
    the events one database transaction wrote (they share ``at``). Read
    along the split's correction chain: a merge re-splits a posted split
    without changing its lines (#1042), so the lines a person wrote stay
    recorded on an earlier row of the chain."""
    return _split_events_many(session, [head_id])[head_id]


def _split_events_many(session: Session, head_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Event]]:
    """``_split_events`` for many splits in one read (#1434); each row
    belongs to one correction chain."""
    ancestry = bank_lineage.correction_ancestry(session, head_ids)
    owner = {row_id: head for head in head_ids for row_id in [head, *ancestry[head]]}
    out: dict[uuid.UUID, list[Event]] = {head: [] for head in head_ids}
    for event in session.execute(
        select(Event).where(id_in(Event.entity_id, owner), Event.type.in_(_BACKING_EVENTS))
    ).scalars():
        assert event.entity_id is not None
        out[owner[event.entity_id]].append(event)
    for found in out.values():
        found.sort(key=lambda e: (e.at, int((e.payload or {}).get("seq", 0))))
    return out


def _next_seq(session: Session, head_id: uuid.UUID) -> int:
    return len(_split_events(session, head_id)) + 1


def _prior_statuses(session: Session, head_id: uuid.UUID) -> dict[str, str]:
    """backing row id -> its status before it was merged, from the split's
    events: the ``transaction.split`` that merged it, any
    ``transaction.split_backing_added`` that attached it later, then any
    ``transaction.split_backing_posted`` that handed a pending's place to its
    posted successor; a ``transaction.split_backing_removed`` forgets it."""
    prior: dict[str, str] = {}
    for event in _split_events(session, head_id):
        payload = event.payload or {}
        if event.type == EVENT_SPLIT:
            for line in payload.get("lines", []):
                for backer in line.get("backing", []):
                    prior[backer["id"]] = backer["status"]
        elif event.type == EVENT_BACKING_REMOVED:
            prior.pop(payload.get("from_id", ""), None)
        else:
            prior.pop(payload.get("from_id", ""), None)
            prior[payload["to_id"]] = payload.get("to_status", "posted")
    return prior


def _event_lines(session: Session, head_id: uuid.UUID) -> list[dict[str, Any]]:
    """The lines of the latest ``transaction.split`` on ``head_id`` (their
    order and backing ids), with backing handed on, attached or detached by
    later events."""
    return _lines_of_events(_split_events(session, head_id))


def _lines_of_events(split_events: list[Event]) -> list[dict[str, Any]]:
    """``_event_lines`` from a split's events, read already."""
    lines: list[dict[str, Any]] = []
    for event in split_events:
        payload = event.payload or {}
        if event.type == EVENT_SPLIT:
            lines = [dict(line) for line in payload.get("lines", [])]
            continue
        if event.type == EVENT_BACKING_ADDED:
            line_of = _recorded_line(lines, payload.get("line"), payload.get("line_amount"))
            if line_of is not None:
                line_of["backing"] = [
                    *line_of.get("backing", []),
                    {"id": payload["to_id"], "status": payload.get("to_status", "posted")},
                ]
            continue
        if event.type == EVENT_BACKING_REMOVED:
            for line in lines:
                line["backing"] = [
                    b for b in line.get("backing", []) if b["id"] != payload.get("from_id")
                ]
            continue
        for line in lines:
            backing = [
                {**b, "id": payload["to_id"]} if b["id"] == payload.get("from_id") else b
                for b in line.get("backing", [])
            ]
            line["backing"] = backing
    return lines


def _recorded_line(lines: list[dict[str, Any]], target: Any, amount: Any) -> dict[str, Any] | None:
    """The recorded line an attach names (target and amount): the first one
    still unbacked, else the first one at all (two equal lines on one
    account are interchangeable). None for a split with no recorded lines
    (a QIF import's), whose backers ``describe_lines`` places by account."""
    if target is None or amount is None:
        return None
    same = [
        line
        for line in lines
        if line.get("target") == target
        and core.quantize(Decimal(str(line["amount"]))) == core.quantize(Decimal(str(amount)))
    ]
    return next((line for line in same if not line.get("backing")), same[0] if same else None)


def describe_lines(session: Session, tx: Transaction) -> list[dict[str, Any]]:
    """The lines of split ``tx``, in the order they were written: ``target``
    (a category path, or ``[account path]``), ``kind`` (``category`` |
    ``account``), ``amount`` (the flat form's sign, a Decimal), ``memo``, and
    for an account line ``account_id``, ``backing_ids`` (the bank rows that
    settle it: a merge's record rows, or rows the old backing merged into
    the split), ``merge_id`` and ``merge_kind`` (``feed_rows`` | ``kept``)
    of the live merge holding it (#1042). A settled line's leg sits on
    ``equity.split_clearing`` and is shown as its ``[Account]`` line. A
    split never written through this module (a QIF import) lists its lines
    largest first. ``posting_id`` and ``tag_ids`` are the line's posting and
    its tags (decision 510)."""
    return describe_lines_many(session, [tx])[tx.id]


def describe_lines_many(
    session: Session, txs: list[Transaction]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """``describe_lines`` for many splits, their merges, backing rows and
    events read once for all of them (#1434: a register page of other
    accounts' splits read each split's lines several times, one split at a
    time)."""
    from purser import merges  # function-local: merges imports this module

    out: dict[uuid.UUID, list[dict[str, Any]]] = {tx.id: [] for tx in txs}
    work: list[tuple[Transaction, list[Posting]]] = []
    for tx in txs:
        own = own_leg(tx)
        if tx.split_account_id is None or own is None:
            continue
        work.append((tx, [p for p in tx.postings if p is not own]))
    if not work:
        return out
    held = merges.assign_postings_many(session, work)
    backers_of = current_backers_many(session, [tx for tx, _ in work])
    recorded_of = {
        head: _lines_of_events(found)
        for head, found in _split_events_many(session, [tx.id for tx, _ in work]).items()
    }
    settled = {m.id: m for _, m in held.values() if m.kind == merges.KIND_FEED_ROWS}
    records = {
        merge_id: [row.id for row in rows]
        for merge_id, rows in merges.record_rows_many(session, settled.values()).items()
    }
    tagged = tags.line_tags(session, [p.id for _, legs in work for p in legs])
    for tx, legs in work:
        out[tx.id] = _describe(tx, legs, held, backers_of[tx.id], recorded_of[tx.id], records)
        for line in out[tx.id]:
            line["tag_ids"] = tuple(tag.id for tag in tagged.get(line["posting_id"], ()))
    return out


def _describe(
    tx: Transaction,
    legs: list[Posting],
    held: "dict[uuid.UUID, tuple[Account, Any]]",
    backers: list[Transaction],
    recorded: list[dict[str, Any]],
    records: dict[uuid.UUID, list[uuid.UUID]],
) -> list[dict[str, Any]]:
    """One split's lines from what ``describe_lines_many`` read."""

    def target_account(p: Posting) -> Account:
        return held[p.id][0] if p.id in held else p.account

    def target_of(p: Posting) -> str:
        account = target_account(p)
        return f"[{account.path}]" if not account.is_virtual else str(account.path)

    backer_account = {
        b.id: next(p.account_id for p in b.postings if not p.account.is_virtual) for b in backers
    }
    ordered: list[tuple[Posting, list[uuid.UUID]]] = []
    remaining = list(legs)
    for recorded_line in recorded:
        match = next(
            (
                p
                for p in remaining
                if target_of(p) == recorded_line.get("target")
                and core.quantize(-Decimal(p.amount))
                == core.quantize(Decimal(recorded_line["amount"]))
            ),
            None,
        )
        if match is None:
            continue
        remaining.remove(match)
        ids = [uuid.UUID(b["id"]) for b in recorded_line.get("backing", [])]
        ordered.append((match, [i for i in ids if i in backer_account]))
    remaining.sort(key=lambda p: (-abs(Decimal(p.amount)), target_of(p)))
    ordered.extend((p, []) for p in remaining)
    # Backers no recorded line names go to the first line on their account.
    claimed = {i for _, ids in ordered for i in ids}
    for backer_id, account_id in backer_account.items():
        if backer_id in claimed:
            continue
        for posting, ids in ordered:
            if posting.account_id == account_id and not posting.account.is_virtual:
                ids.append(backer_id)
                break
    out: list[dict[str, Any]] = []
    for posting, ids in ordered:
        account = target_account(posting)
        is_account = not account.is_virtual
        line: dict[str, Any] = {
            "target": target_of(posting),
            "kind": "account" if is_account else "category",
            "amount": core.quantize(-Decimal(posting.amount)),
            "memo": posting.memo,
            "takes_difference": posting.takes_difference,
            "posting_id": posting.id,
        }
        if is_account:
            merge = held[posting.id][1] if posting.id in held else None
            line["account_id"] = account.id
            line["legacy_backing_ids"] = ids
            line["backing_ids"] = [
                *ids,
                *(records.get(merge.id, []) if merge is not None else []),
            ]
            line["merge_id"] = merge.id if merge is not None else None
            line["merge_kind"] = merge.kind if merge is not None else None
        out.append(line)
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _require_write(token: ApiToken | None, what: str) -> None:
    if token is not None and not security.can_write(token.scopes):
        raise SplitError(f"{what} requires write scope")


def _only_clearing_system_legs(tx: Transaction) -> bool:
    """A split whose only system legs are on ``equity.split_clearing``: a
    split a merge settled a line of (#1042), still the person's split."""
    return tx.split_account_id is not None and all(
        ledger_service.is_split_clearing(p.account)
        for p in tx.postings
        if ledger_service.is_system_account(p.account)
    )


def _refuse_row(session: Session, tx: Transaction) -> None:
    """The rows a split never takes, each refusal naming what to do."""
    from purser import transfers  # function-local: transfers imports matching

    if tx.status == core.Status.VOID.value:
        raise SplitError("void transactions are immutable lineage")
    if tx.status == core.Status.EXPECTED.value:
        raise SplitError(
            "an expected transaction is not split: split the row once it is pending or posted"
        )
    if tx.status == core.Status.POSTED.value:
        ledger_service.refuse_corrected(session, tx)
    if transfers.is_transfer(tx):
        raise SplitError(
            "a transfer is not split: unlink it, or convert it back to a category, first"
        )
    if ledger_service.has_clearing_leg(tx.postings) and tx.split_account_id is None:
        from purser import merges

        merges.refuse(session, tx, "splitting it")
    if ledger_service.has_system_leg(tx.postings) and not _only_clearing_system_legs(tx):
        raise SplitError(
            "this row moves with a securities trade or an asset's value; it cannot be split"
        )
    _assert_accounts_open(session, {p.account_id for p in tx.postings})


def _resolve_target(
    session: Session, target: str, own: Posting, *, settled: bool = False
) -> tuple[Account, bool]:
    ref = core.parse_transfer_target(target)
    if ref is not None:
        account = ledger_service.resolve_account(session, ref)
        if account.is_virtual:
            raise SplitError(f"{account.path} is a category; write it without brackets")
        if account.id == own.account_id:
            raise SplitError(
                f"a split line cannot be the split's own account ({account.path}); "
                "lines name a category or another account"
            )
        if (
            not settled
            and account.closed_at is not None
            and account.id not in session.info.get("historical_accounts", ())
        ):
            raise SplitError(closed_account(account.path))
        if account.currency.strip() != own.currency.strip():
            raise SplitError("currency mismatch (v1 has no FX)")
        return account, True
    account = ledger_service.resolve_account(session, target)
    if not account.is_virtual:
        raise SplitError(
            f"{account.path} is a real account; write it as [{account.path}] for an account line"
        )
    ledger_service.refuse_system_account(account)
    ledger_service.check_category_currency(own.currency, account)
    return account, False


def _load_rows(session: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, Transaction]:
    if not ids:
        return {}
    return {
        row.id: row
        for row in session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id.in_(ids))
        ).scalars()
    }


def _check_backer(session: Session, row: Transaction, line: "_Line", split: Transaction) -> None:
    """A bank row may settle an [Account] line when it is a live single bank
    row on that account that carries a bank line and that nothing else holds
    (``merges.row_refusal``: no match, transfer, void or other merge)."""
    from purser import merges

    if row.id == split.id:
        raise SplitError(f"transaction {row.id} is the one being split")
    refusal = merges.row_refusal(session, row, line.account)
    if refusal is not None:
        raise SplitError(f"transaction {row.id} {refusal}")


@dataclass
class _Plan:
    tx: Transaction
    own: Posting
    lines: list[_Line]
    specs: list[core.PostingSpec]
    # The old model's backing rows (decision 118), on a split that still has
    # them: kept as they are, or restored when not named.
    existing: list[Transaction]
    kept: list[Transaction]
    dropped: list[Transaction]
    # line index -> the rows a merge should settle it with (#1042)
    added: dict[int, list[Transaction]]
    # line index -> the line's current record rows, when unchanged
    unchanged: set[int]
    # line index -> the live merge to undo (a same-lines re-split that
    # names other rows, or none, for a settled line)
    undo: dict[int, uuid.UUID]
    current: list[dict[str, Any]]


def kept_tags(
    current: list[dict[str, Any]], lines: list[tuple[str, Decimal, str | None]]
) -> list[tuple[uuid.UUID, ...]]:
    """For each new ``(target, amount, memo)`` line, the tags of the
    ``current`` line it replaces (``_replaced``); none for a new line."""
    replaced = _replaced(current, lines)
    return [replaced[i]["tag_ids"] if i in replaced else () for i in range(len(lines))]


def _replaced(
    current: list[dict[str, Any]], lines: list[tuple[str, Decimal, str | None]]
) -> dict[int, dict[str, Any]]:
    """The ``current`` line each new line replaces, by the new one's index: the
    same line, else one of the same target and amount, else one of the same
    target, else one of the same amount. Each is replaced once."""
    left = list(current)
    found: dict[int, dict[str, Any]] = {}
    for same in (slice(3), slice(2), slice(1), slice(1, 2)):  # target, amount, memo
        for index, line in enumerate(lines):
            if index in found:
                continue
            for old in left:
                if (old["target"], old["amount"], old["memo"] or None)[same] == line[same]:
                    left.remove(old)
                    found[index] = old
                    break
    return found


def take_line_tags(
    session: Session,
    tx: Transaction,
    lines: list[dict[str, Any]],
    *,
    token_id: uuid.UUID | None,
    keep: Collection[uuid.UUID] = (),
) -> None:
    """Give each line of split ``tx`` the tags of the one of ``lines``
    (another row's, as ``describe_lines`` reads them) it stands for. A tag of
    ``keep`` that none of those has stays on the lines of ``tx`` that have it."""
    if tx.split_account_id is None:
        return
    session.expire(tx, ["postings"])
    own = describe_lines(session, tx)
    stands_for = _replaced(lines, [(x["target"], x["amount"], x["memo"] or None) for x in own])
    stay = set(keep).difference(*(line["tag_ids"] for line in lines))
    tags.set_line_tags(
        session,
        tx_id=tx.id,
        lines={
            own[i]["posting_id"]: [*line["tag_ids"], *stay.intersection(own[i]["tag_ids"])]
            for i, line in stands_for.items()
        },
        token_id=token_id,
        chosen=False,
    )


def _plan(
    session: Session,
    tx: Transaction,
    requested: list[LineInput],
    *,
    carried: bool = False,
) -> _Plan:
    # The split row first, and its backing read under that lock: every
    # writer of a split's lines and their settlement takes the split before
    # its rows (the LOCK ORDER in ``merges``).
    ledger_service.lock_rows(session, [tx])
    _refuse_row(session, tx)
    own = own_leg(tx)
    if own is None:
        raise SplitError(
            "only a row with one account leg and one category, or a split, can be split"
        )
    if len(requested) < 2 and not carried:
        raise SplitError("a split needs at least two lines; one line is a flat row")
    existing = current_backers(session, tx)
    existing_ids = {b.id for b in existing}
    current = describe_lines(session, tx) if tx.split_account_id is not None else []
    lines: list[_Line] = []
    asked: list[list[uuid.UUID]] = []
    if sum(item.takes_difference for item in requested) > 1:
        raise SplitError("choose one category line to take the difference")
    for item in requested:
        account, is_account = _resolve_target(session, item.target, own, settled=item.settled)
        memo = item.memo.strip() if item.memo and item.memo.strip() else None
        if item.backing_ids and not is_account:
            raise SplitError(f"{account.path} is a category line; only an [Account] line is backed")
        if item.takes_difference and is_account:
            raise SplitError("only a category line takes the difference")
        lines.append(
            _Line(
                account,
                is_account,
                core.quantize(item.amount),
                memo,
                takes_difference=item.takes_difference,
            )
        )
        asked.append(list(item.backing_ids))
    before = kept_tags(current, [(line.target, line.amount, line.memo) for line in lines])
    for line, item, kept in zip(lines, requested, before, strict=True):
        line.tags = item.tags if item.tags is not None else kept
    clearing = (
        ledger_service.split_clearing_account(session)
        if any(line.settled for line in requested)
        else None
    )
    try:
        specs = core.expand_split(
            account_id=own.account_id,
            amount=Decimal(own.amount),
            lines=[
                core.SplitLine(
                    clearing.id if item.settled and clearing is not None else line.account.id,
                    line.amount,
                    line.memo,
                    line.is_account,
                    line.takes_difference,
                    line.tags,
                )
                for line, item in zip(lines, requested, strict=True)
            ],
            currency=own.currency.strip(),
            carried=carried,
        )
    except ValueError as exc:
        raise SplitError(f"not a split: {exc}") from exc
    flat_ids = [i for ids in asked for i in ids]
    if len(set(flat_ids)) != len(flat_ids):
        raise SplitError("a bank transaction can back one line only")
    fresh = [i for i in flat_ids if i not in existing_ids]
    following = bank_lineage.current_rows(session, fresh) if fresh else {}
    resolved = [[i if i in existing_ids else following[i] for i in ids] for ids in asked]
    rows = _load_rows(session, [i for ids in resolved for i in ids])
    missing = [str(i) for ids in resolved for i in ids if i not in rows]
    if missing:
        raise SplitError(f"bank transaction not found: {', '.join(missing)}")
    same = tx.split_account_id is not None and [
        (line["target"], core.quantize(line["amount"]), line["memo"] or None) for line in current
    ] == [(line.target, core.quantize(line.amount), line.memo) for line in lines]
    added: dict[int, list[Transaction]] = {}
    unchanged: set[int] = set()
    undo: dict[int, uuid.UUID] = {}
    for index, (line, ids) in enumerate(zip(lines, resolved, strict=True)):
        line.backers = [rows[i] for i in ids]
        now = current[index] if same else None
        records = (
            [
                i
                for i in now.get("backing_ids", [])
                if i not in set(now.get("legacy_backing_ids", []))
            ]
            if now is not None and now.get("merge_kind") == "feed_rows"
            else []
        )
        legacy = [i for i in ids if i in existing_ids]
        new = [i for i in ids if i not in existing_ids]
        if records and (
            set(new) == set(records)
            or (
                not ids
                and not requested[index].backing_supplied
                and any(
                    old["takes_difference"] != line.takes_difference
                    for old, line in zip(current, lines, strict=True)
                )
            )
        ):
            unchanged.add(index)
            continue
        if records:
            undo[index] = now["merge_id"]  # type: ignore[index]
        for i in legacy:
            row = rows[i]
            if row.postings and not any(
                p.account_id == line.account.id and not p.account.is_virtual for p in row.postings
            ):
                raise SplitError(f"transaction {row.id} is not on {line.account.path}")
        if new:
            added[index] = [rows[i] for i in new]
        if line.backers:
            total = sum(
                (
                    Decimal(next(p.amount for p in b.postings if not p.account.is_virtual))
                    for b in line.backers
                ),
                Decimal(0),
            )
            if core.quantize(total) != line.leg:
                raise SplitError(
                    f"the bank transactions backing {line.target} sum to {core.quantize(total)}; "
                    f"the line books {line.leg} on that account (its amount {line.amount}, negated)"
                )
    # A split a merge settled a line of keeps its lines until the merge is
    # undone (#1042 A8): a lines-changing re-split would leave the merge
    # naming a line that is gone.
    if not same and tx.split_account_id is not None:
        from purser import merges

        merges.refuse(session, tx, "changing its lines")
    # Then the rows (``ledger.lock_rows``), after the split.
    every_new = [r for rs in added.values() for r in rs]
    ledger_service.lock_rows(session, [*existing, *every_new])
    for index, new_rows in added.items():
        for row in new_rows:
            _check_backer(session, row, lines[index], tx)
    requested_ids = {b.id for line in lines for b in line.backers}
    return _Plan(
        tx=tx,
        own=own,
        lines=lines,
        specs=specs,
        existing=existing,
        kept=[b for b in existing if b.id in requested_ids],
        dropped=[b for b in existing if b.id not in requested_ids],
        added=added,
        unchanged=unchanged,
        undo=undo,
        current=current,
    )


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _rewrite_in_place(
    session: Session,
    *,
    tx: Transaction,
    specs: list[core.PostingSpec],
    split_account_id: uuid.UUID | None,
    token: ApiToken | None,
    action: str,
    audit_extra: dict[str, Any],
) -> Transaction:
    """A manual pending row takes its new postings in place (DESIGN §4: a
    pending row is freely editable), audited like a correction."""
    before = ledger_service._tx_audit_shape(tx, ledger_service._specs_of(tx))
    for posting in list(tx.postings):
        session.delete(posting)
    session.flush()
    for spec in specs:
        session.add(
            Posting(
                transaction_id=tx.id,
                account_id=spec.account_id,
                amount=spec.amount,
                currency=spec.currency,
                memo=spec.memo,
                takes_difference=spec.takes_difference,
                tag_links=[PostingTag(tag_id=tag_id) for tag_id in spec.tags],
            )
        )
    tx.split_account_id = split_account_id
    session.flush()
    session.expire(tx, ["postings"])
    balances.mark_dirty(session, tx.date)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after={**ledger_service._tx_audit_shape(tx, specs), **audit_extra},
    )
    return tx


def _write(
    session: Session,
    *,
    tx: Transaction,
    specs: list[core.PostingSpec],
    split_account_id: uuid.UUID | None,
    token: ApiToken | None,
    action: str,
    audit_extra: dict[str, Any],
    origin: core.Origin | None = None,
    payee: str | None = None,
    split_line_date: date_type | None = None,
    chosen: bool = False,
) -> Transaction:
    """A posted row through reversal + replacement (``origin``: the
    replacement's, default the actor's), a manual pending in place.
    ``chosen``: a person or an agent wrote these lines."""
    tags_before = tags.snapshots(session, [tx.id])[tx.id]
    token_id = token.id if token else None
    by_schedule = audit_extra.get("source") == "schedule" and "schedule_id" in audit_extra
    why = {key: audit_extra[key] for key in ("source", "schedule_id")} if by_schedule else None
    if tx.status == core.Status.POSTED.value:
        head = ledger_service.reverse_and_replace_with_specs(
            session,
            tx=tx,
            token=token,
            replacement_specs=specs,
            action=action,
            audit_extra=audit_extra,
            split_account_id=split_account_id,
            origin=origin,
            payee_name=payee,
            split_line_date=split_line_date,
        )
        tags.record_line_changes(session, head.id, tags_before, token_id, why, chosen=chosen)
        return head
    if payee is not None:
        tx.payee = ledger_service.resolve_payee(session, payee) if payee else None
    if split_account_id is None or split_line_date is not None:
        tx.split_line_date = split_line_date
    _rewrite_in_place(
        session,
        tx=tx,
        specs=specs,
        split_account_id=split_account_id,
        token=token,
        action=action,
        audit_extra=audit_extra,
    )
    tags.record_line_changes(session, tx.id, tags_before, token_id, why, chosen=chosen)
    return tx


def _restore(
    session: Session,
    rows: list[Transaction],
    prior: dict[str, str],
    token: ApiToken | None,
) -> list[Transaction]:
    from purser import transfers  # function-local: transfers imports matching

    clones = []
    for row in rows:
        status = core.Status(prior.get(str(row.id), core.Status.POSTED.value))
        clone, _ = transfers.resurrect_original(session, row, status=status, token=token)
        balances.mark_dirty(session, row.date)
        clones.append(clone)
    return clones


def _close_split_cards(
    session: Session,
    row_ids: list[uuid.UUID],
    *,
    token: ApiToken | None,
    reason: str,
    via_suggestion: uuid.UUID | None,
) -> None:
    roots = bank_lineage.correction_roots(session, row_ids)
    fingerprints = {suggestions_service.split_fingerprint(root) for root in roots.values()}
    rows = session.execute(
        select(Suggestion).where(
            Suggestion.kind == suggestions_service.KIND_SPLIT,
            Suggestion.status == suggestions_service.STATUS_OPEN,
            Suggestion.fingerprint.in_(fingerprints),
        )
    ).scalars()
    for card in list(rows):
        if card.id == via_suggestion:
            continue
        suggestions_service._close_card(
            session,
            card,
            status=suggestions_service.STATUS_WITHDRAWN,
            actor_token_id=token.id if token else None,
            reason=reason,
        )


def _withdraw_pair_cards(session: Session, rows: list[Transaction], token: ApiToken | None) -> None:
    """A row merged into a split pairs with nothing any more: withdraw open
    transfer_pair cards naming it (the sweep after the next import would)."""
    if not rows:
        return
    roots = bank_lineage.correction_roots(session, [r.id for r in rows])
    for root in set(roots.values()):
        cards = session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions_service.KIND_TRANSFER_PAIR,
                Suggestion.status == suggestions_service.STATUS_OPEN,
                Suggestion.fingerprint.contains(str(root), autoescape=True),
            )
        ).scalars()
        for card in list(cards):
            suggestions_service._close_card(
                session,
                card,
                status=suggestions_service.STATUS_WITHDRAWN,
                actor_token_id=token.id if token else None,
                reason="transaction.split",
            )


# ---------------------------------------------------------------------------
# The old model's backing rows (decision 118), on splits that still have them
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LineRef:
    """One ``[Account]`` line as the attach events and the split_backing
    cards name it: its target (``[account path]``) and its amount in the
    flat form's sign. Two equal lines on one account are interchangeable."""

    target: str
    amount: Decimal

    @property
    def leg(self) -> Decimal:
        return -core.quantize(self.amount)


def _real_leg_amount(row: Transaction) -> Decimal:
    return core.quantize(Decimal(next(p.amount for p in row.postings if not p.account.is_virtual)))


def detach_rows(
    session: Session,
    *,
    head: Transaction,
    rows: list[Transaction],
    token: ApiToken | None,
    reason: str,
) -> list[Transaction]:
    """Restore rows the old model merged into split ``head`` (decision 118):
    each comes back as a clone carrying its prior status and its content
    hash (``transfers.resurrect_original``, as un-split restores it), the
    split untouched. A re-split or a historical edit that leaves such a row
    out uses it. Returns the clones, in ``rows`` order."""
    if not rows:
        return []
    # Every row must still back this split, read now under the caller's
    # locks: a second restore would make a second live copy of the bank row.
    backing_now = {b.id for b in current_backers(session, head)}
    stale = [str(r.id) for r in rows if r.id not in backing_now]
    if stale:
        raise SplitError(
            f"row {', '.join(stale)} no longer backs this split; it was detached meanwhile"
        )
    line_of: dict[uuid.UUID, LineRef] = {}
    for described in describe_lines(session, head):
        for backer_id in described.get("legacy_backing_ids", []):
            line_of[backer_id] = LineRef(described["target"], described["amount"])
    prior = _prior_statuses(session, head.id)
    clones = _restore(session, rows, prior, token)
    for row, clone in zip(rows, clones, strict=True):
        ref = line_of.get(row.id)
        events.emit(
            session,
            type_=EVENT_BACKING_REMOVED,
            entity_type="transaction",
            entity_id=head.id,
            payload={
                "seq": _next_seq(session, head.id),
                "transaction_id": str(head.id),
                "line": ref.target if ref else None,
                "line_amount": str(core.quantize(ref.amount)) if ref else None,
                "from_id": str(row.id),
                "restored_id": str(clone.id),
                "status": clone.status,
                "reason": reason,
            },
        )
        audit.record(
            session,
            actor_token_id=token.id if token else None,
            action="transaction.split_detach",
            entity_type="transaction",
            entity_id=row.id,
            before={"status": core.Status.VOID.value, "superseded_by": str(head.id)},
            after={
                "restored_id": str(clone.id),
                "status": clone.status,
                "line": ref.target if ref else None,
                "reason": reason,
            },
        )
    session.flush()
    return clones


def _plan_out(plan: _Plan) -> dict[str, Any]:
    return {
        "account": str(plan.own.account.path),
        "amount": core.quantize(Decimal(plan.own.amount)),
        "lines": [
            {
                "target": line.target,
                "kind": "account" if line.is_account else "category",
                "amount": line.amount,
                "memo": line.memo,
                "takes_difference": line.takes_difference,
                "tag_ids": line.tags,
                **({"backing_ids": [str(b.id) for b in line.backers]} if line.is_account else {}),
            }
            for line in plan.lines
        ],
        "backing_added": [str(b.id) for rows in plan.added.values() for b in rows],
        "backing_restored": [str(b.id) for b in plan.dropped],
    }


def _settle_lines(
    session: Session,
    *,
    head_id: uuid.UUID,
    plan: _Plan,
    token: ApiToken | None,
    via_suggestion: uuid.UUID | None,
) -> uuid.UUID:
    """After a split write: undo the merges a same-lines re-split dropped,
    then settle each line named with new rows by a merge of that line and
    those rows (#1042: ``backing_ids`` is the merge's alias). Returns the
    split's head after them (a merge re-splits a posted split)."""
    from purser import merges

    for index, merge_id in plan.undo.items():
        record = merges.get_merge(session, merge_id)
        if record.unmerged_at is not None:
            continue
        if len(record.entries) > 1:
            raise SplitError(
                f"line {index + 1} is matched as one of {len(record.entries)} split "
                f"entries ({merge_id}); undo the match first (DELETE /merges/{merge_id})"
            )
        merges.unmerge(session, merge_id=merge_id, token=token)
    for index, rows in sorted(plan.added.items()):
        head_id = bank_lineage.current_rows(session, [head_id])[head_id]
        try:
            merges.merge(
                session,
                entries=[merges.EntryRef(transaction_id=head_id, line=index + 1)],
                row_ids=[r.id for r in rows],
                token=token,
                account_ref=str(plan.lines[index].account.id),
                suggestion_id=via_suggestion,
            )
        except merges.MergeError as exc:
            raise SplitError(str(exc)) from exc
    return bank_lineage.current_rows(session, [head_id])[head_id]


def destination_ids(
    session: Session, tx: Transaction, targets: list[str], *, include_own: bool = False
) -> set[uuid.UUID]:
    """The real account locks needed for writes to the split and its lines."""
    ids = {
        p.account_id
        for p in tx.postings
        if not p.account.is_virtual and (include_own or p.account_id != tx.split_account_id)
    }
    if tx.split_account_id is not None:
        from purser import merges

        root = bank_lineage.correction_roots(session, [tx.id])[tx.id]
        ids |= {m.account_id for _, m in merges.live_entries(session, [root]).get(root, [])}
    for target in targets:
        ref = core.parse_transfer_target(target)
        if ref is None:
            continue
        try:
            ids.add(ledger_service.resolve_account(session, ref).id)
        except LedgerError:
            continue  # _plan names the bad target
    return ids


def _lock_destinations(
    session: Session, tx: Transaction, targets: list[str], *, include_own: bool = False
) -> None:
    from purser import locks

    locks.lock_accounts(session, destination_ids(session, tx, targets, include_own=include_own))


def split_transaction(
    session: Session,
    *,
    tx_id: uuid.UUID,
    lines: list[LineInput],
    token: ApiToken | None,
    dry_run: bool = False,
    via_suggestion: uuid.UUID | None = None,
    allow_sole_account: bool = False,
) -> dict[str, Any]:
    """Create or replace the split of a row (DESIGN §3.3, decision 118).

    The row keeps its real leg at the bank's exact amount; ``lines`` (two or
    more) replace whatever category or lines it had. Rows named on an
    ``[Account]`` line (``backing_ids``) settle it: the line and the rows
    become a merge (#1042, decision 185). A re-split whose lines equal the
    current ones and differ only in the rows named undoes and makes those
    merges; a lines-changing re-split of a split a merge settled is refused
    (unmerge first). A posted row becomes a reversal + replacement (the
    split), a manual pending row is rewritten in place. ``dry_run``
    validates everything and writes nothing. ``token=None`` is a system
    actor."""
    _require_write(token, "splitting a transaction")
    if token is None:
        raise SplitError("a split is written by a person or an agent, never automatically")
    tx = _load(session, tx_id)
    ids: set[uuid.UUID] = set()
    if tx.status == core.Status.POSTED:
        ids.update(p.account_id for p in tx.postings)
        for item in lines:
            if ref := core.parse_transfer_target(item.target):
                ids.add(ledger_service.resolve_account(session, ref).id)
    with ledger_service.historical_accounts(session, ids):
        if tx.status == core.Status.POSTED and tx.split_account_id:
            from purser import historical_edits, merges

            if merges.merges_of_split(session, tx) or merges.kept_of_split(session, tx):
                return historical_edits.edit_settled_split(session, tx, lines, token, dry_run)
        return _split(
            session,
            tx_id=tx_id,
            lines=lines,
            token=token,
            dry_run=dry_run,
            via_suggestion=via_suggestion,
            allow_sole_account=allow_sole_account,
        )


def apply_replacement(
    session: Session,
    *,
    tx_id: uuid.UUID,
    lines: list[LineInput],
    token: ApiToken | None,
    audit_extra: dict[str, Any],
    line_extra: dict[int, dict[str, Any]],
    payee: str | None = None,
    split_line_date: date_type | None = None,
) -> dict[str, Any]:
    """Write lines Purser already chose: an established bank-row
    replacement, or an entered occurrence's schedule lines (decision 308)."""
    return _split(
        session,
        tx_id=tx_id,
        lines=lines,
        token=token,
        audit_extra=audit_extra,
        line_extra=line_extra,
        carried=True,
        payee=payee,
        split_line_date=split_line_date,
    )


def _split(
    session: Session,
    *,
    tx_id: uuid.UUID,
    lines: list[LineInput],
    token: ApiToken | None,
    dry_run: bool = False,
    via_suggestion: uuid.UUID | None = None,
    audit_extra: dict[str, Any] | None = None,
    line_extra: dict[int, dict[str, Any]] | None = None,
    carried: bool = False,
    allow_sole_account: bool = False,
    payee: str | None = None,
    split_line_date: date_type | None = None,
) -> dict[str, Any]:
    """The body of a split write, whether entered or carried."""
    check_limits(lines)
    tx = _load(session, tx_id)
    # The matcher already holds the bank line. A category-only match keeps
    # its real posting's amount and has no account lines to lock or settle.
    if not carried:
        _lock_destinations(session, tx, [line.target for line in lines], include_own=True)
    plan = _plan(session, tx, lines, carried=carried or allow_sole_account)
    out = _plan_out(plan)
    if dry_run:
        return {"dry_run": True, "transaction_id": str(tx.id), **out}
    from purser import merges

    same = tx.split_account_id is not None and [
        (line["target"], core.quantize(line["amount"]), line["memo"] or None)
        for line in plan.current
    ] == [(line.target, core.quantize(line.amount), line.memo) for line in plan.lines]
    marker_changed = same and [line["takes_difference"] for line in plan.current] != [
        line.takes_difference for line in plan.lines
    ]
    if marker_changed and plan.unchanged:
        from dataclasses import replace

        clearing = ledger_service.split_clearing_account(session)
        for index in plan.unchanged:
            if plan.current[index]["merge_kind"] == merges.KIND_FEED_ROWS:
                plan.specs[index + 1] = replace(plan.specs[index + 1], account_id=clearing.id)
    if same and not marker_changed:
        # A line settled the old way and kept, whose folded rows this
        # re-split leaves out is no longer kept: its rows come back, so it
        # waits for them like any unbacked line.
        dropped = {b.id for b in plan.dropped}
        for now in plan.current:
            if now.get("merge_kind") == merges.KIND_KEPT and dropped & set(
                now.get("legacy_backing_ids", [])
            ):
                merges.unmerge(
                    session,
                    merge_id=now["merge_id"],
                    token=token,
                    reason=merges.REASON_SPLIT,
                )
        restored = detach_rows(
            session, head=tx, rows=plan.dropped, token=token, reason="transaction.split"
        )
        retagged = {
            now["posting_id"]: line.tags
            for now, line in zip(plan.current, plan.lines, strict=True)
            if set(now["tag_ids"]) != set(line.tags)
        }
        if retagged:  # no correction: the lines themselves are the same
            tags.set_line_tags(
                session,
                tx_id=tx.id,
                lines=retagged,
                token_id=token.id if token else None,
                chosen=not carried,
            )
        head_id = _settle_lines(
            session, head_id=tx.id, plan=plan, token=token, via_suggestion=via_suggestion
        )
        head = _load(session, head_id)
        merges.follow_starting_figures(session, [tx, head, *restored])
        session.expire(head, ["postings"])
        return {
            "transaction_id": str(head.id),
            "replaces_id": str(tx.id) if head.id != tx.id else None,
            "status": head.status,
            **out,
            "restored_ids": [str(c.id) for c in restored],
        }
    was_split = tx.split_account_id is not None
    # A lines-changing re-split ends what keeps the old lines (#1042 A3).
    for record in merges.kept_of_split(session, tx) if was_split else []:
        merges.unmerge(session, merge_id=record.id, token=token, reason=merges.REASON_SPLIT)
    prior = _prior_statuses(session, tx.id)
    event_lines = [
        {
            "target": line.target,
            "amount": str(line.amount),
            "backing": [
                {"id": str(b.id), "status": prior.get(str(b.id), b.status)}
                for b in line.backers
                if b.id in {k.id for k in plan.kept}
            ],
        }
        for line in plan.lines
    ]
    # What the audit row records beside the lines (decision 189: the
    # difference a schedule's line took); the event keeps its declared shape.
    audit_lines = [
        {
            **entry,
            "takes_difference": plan.lines[index].takes_difference,
            **(line_extra or {}).get(index, {}),
        }
        for index, entry in enumerate(event_lines)
    ]
    head = _write(
        session,
        tx=tx,
        specs=plan.specs,
        split_account_id=plan.own.account_id,
        token=token,
        action="transaction.split",
        payee=payee,
        split_line_date=split_line_date,
        chosen=not carried,
        audit_extra={
            "split_lines": audit_lines,
            "backing_added": out["backing_added"],
            "backing_restored": out["backing_restored"],
            "replaced_split": was_split,
            **(audit_extra or {}),
        },
    )
    if head.schedule_id is not None and token is not None:
        from purser import schedules

        schedules.touch_instance(session, head, pin=True)
    restored = _restore(session, plan.dropped, prior, token)
    carry_folded(session, plan.kept, head)
    _close_split_cards(
        session, [tx.id], token=token, reason="transaction.split", via_suggestion=via_suggestion
    )
    events.emit(
        session,
        type_=EVENT_SPLIT,
        entity_type="transaction",
        entity_id=head.id,
        payload={
            "seq": _next_seq(session, head.id),
            "transaction_id": str(head.id),
            "replaces_id": str(tx.id) if head.id != tx.id else None,
            "account": out["account"],
            "amount": str(out["amount"]),
            "lines": event_lines,
            "restored_ids": [str(c.id) for c in restored],
        },
    )
    session.expire(head, ["postings"])
    head_id = _settle_lines(
        session, head_id=head.id, plan=plan, token=token, via_suggestion=via_suggestion
    )
    from purser import split_backing  # function-local: it imports this module

    split_backing.withdraw_stale(session, actor_token_id=token.id if token else None)
    final = _load(session, head_id)
    if not carried or any(line.is_account for line in plan.lines):
        merges.follow_starting_figures(session, [tx, final, *restored])
    session.expire(final, ["postings"])
    return {
        "transaction_id": str(final.id),
        "replaces_id": str(tx.id) if final.id != tx.id else None,
        "status": final.status,
        **out,
        "restored_ids": [str(c.id) for c in restored],
    }


def remove_split(
    session: Session,
    *,
    tx_id: uuid.UUID,
    token: ApiToken,
    category_ref: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """A person or an agent removes a split: ``unsplit_transaction``, with the
    category they name recorded as their choice (#1611). Purser removing one
    itself (an undone match, a purge) names nothing for them."""
    result = unsplit_transaction(
        session, tx_id=tx_id, token=token, category_ref=category_ref, dry_run=dry_run
    )
    if category_ref and not dry_run:
        head = _load(session, uuid.UUID(result["transaction_id"]))
        category = ledger_service.resolve_account(session, category_ref)
        hand_entries.keep_choice(session, head, category)
    return result


def unsplit_transaction(
    session: Session,
    *,
    tx_id: uuid.UUID,
    token: ApiToken | None,
    category_ref: str | None = None,
    dry_run: bool = False,
    origin: core.Origin | None = None,
    released_expected_id: uuid.UUID | None = None,
    payee: str | None = None,
) -> dict[str, Any]:
    """Remove a split (decision 118): the row goes back to one real leg and
    one category — ``category_ref``, else the uncategorized placeholder for
    its sign. ``origin`` is a posted row's replacement's (default the
    actor's): undoing a schedule's split gives the row back to automation
    (``rule``, decision 189). Refused while a merge settles one of its lines (#1042 A8:
    unmerge first); a kept entry's record ends with it, and any row the old
    backing merged into it comes back exactly as it was. ``token=None`` is a
    system actor (the account purge)."""
    from purser import merges

    _require_write(token, "removing a split")
    tx = _load(session, tx_id)
    if tx.split_account_id is None:
        raise SplitError("this row is not a split")
    if tx.status not in matching.MATCHABLE_STATUSES:
        raise SplitError(f"transaction is {tx.status}, not a live split")
    if tx.status == core.Status.POSTED.value:
        ledger_service.refuse_corrected(session, tx)
    own = own_leg(tx)
    if own is None:  # unreachable: the marker names a real leg of the row
        raise SplitError("this split has no leg on its own account")
    if category_ref:
        category = ledger_service.resolve_account(session, category_ref)
        if not category.is_virtual:
            raise SplitError(f"{category.path} is not a category")
        ledger_service.refuse_system_account(category)
        ledger_service.check_category_currency(own.currency, category)
    else:
        from purser.feed.importer import _uncategorized

        category = _uncategorized(session, income=Decimal(own.amount) > 0)
    # The accounts first, then the split, then its backing read under that
    # lock (the LOCK ORDER in ``merges``).
    _lock_destinations(session, tx, [])
    ledger_service.lock_rows(session, [tx])
    if tx.split_account_id is None or tx.status not in matching.MATCHABLE_STATUSES:
        raise SplitError("this split changed while waiting; read it again")
    if tx.status == core.Status.POSTED.value:
        ledger_service.refuse_corrected(session, tx)
    try:
        merges.refuse(session, tx, "removing the split")
    except merges.MergeError as exc:
        raise SplitError(str(exc)) from exc
    # Undo already reopened this transaction. A rejected match must not
    # turn its original into a backing row that the unsplit restores again.
    backers = [row for row in current_backers(session, tx) if row.id != released_expected_id]
    ledger_service.lock_rows(session, backers)
    specs = core.expand_flat(
        account_id=own.account_id,
        category_id=category.id,
        amount=Decimal(own.amount),
        currency=own.currency.strip(),
    )
    out = {
        "account": str(own.account.path),
        "amount": core.quantize(Decimal(own.amount)),
        "category": str(category.path),
        "backing_restored": [str(b.id) for b in backers],
    }
    if dry_run:
        return {"dry_run": True, "transaction_id": str(tx.id), **out}
    for record in merges.kept_of_split(session, tx):
        merges.unmerge(session, merge_id=record.id, token=token, reason=merges.REASON_UNSPLIT)
    prior = _prior_statuses(session, tx.id)
    head = _write(
        session,
        tx=tx,
        specs=specs,
        split_account_id=None,
        token=token,
        action="transaction.unsplit",
        audit_extra={
            "backing_restored": out["backing_restored"],
            **({"category_selected": True} if category_ref else {}),
        },
        origin=origin,
        payee=payee,
    )
    restored = _restore(session, backers, prior, token)
    from purser import split_backing  # function-local: it imports this module

    split_backing.withdraw_stale(session, actor_token_id=token.id if token else None)
    merges.follow_starting_figures(session, [tx, head, *restored])
    events.emit(
        session,
        type_=EVENT_UNSPLIT,
        entity_type="transaction",
        entity_id=tx.id,
        payload={
            "transaction_id": str(head.id),
            "replaces_id": str(tx.id) if head.id != tx.id else None,
            "account": out["account"],
            "category": out["category"],
            "restored_ids": [str(c.id) for c in restored],
        },
    )
    session.expire(head, ["postings"])
    return {
        "transaction_id": str(head.id),
        "replaces_id": str(tx.id) if head.id != tx.id else None,
        "status": head.status,
        **out,
        "restored_ids": [str(c.id) for c in restored],
    }


def refuse_void_with_backing(session: Session, tx: Transaction) -> None:
    """A split a merge settled a line of, or a merge's record row, is never
    voided by hand (#1042 A8): unmerge first. A split still carrying the
    old model's backing rows is not either: remove the split first (it
    restores them)."""
    from purser import merges

    try:
        merges.refuse(session, tx, "a void")
    except merges.MergeError as exc:
        raise SplitError(str(exc)) from exc
    if tx.split_account_id is not None and current_backers(session, tx):
        raise SplitError(
            "this split carries backing bank transactions; remove the split first (it "
            "restores them)"
        )


def splits_touching(session: Session, account_id: uuid.UUID) -> list[Transaction]:
    """Live splits with a leg on ``account_id`` — the account purge removes
    them first, so the bank line on the split's own account and every backing
    row on another account survive the delete."""
    return list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.split_account_id.is_not(None),
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Posting.account_id == account_id,
                bank_lineage.chain_head_clause(),
            )
            .distinct()
        ).scalars()
    )


# ---------------------------------------------------------------------------
# Backing candidates
# ---------------------------------------------------------------------------


def backing_candidates(
    session: Session,
    *,
    tx_id: uuid.UUID,
    account_ref: str,
    amount: Decimal | None = None,
    window_days: int = BACKING_WINDOW_DAYS,
    limit: int = CANDIDATES_MAX,
) -> dict[str, Any]:
    """Bank rows on ``account_ref`` that could settle an ``[Account]`` line
    of the split of ``tx_id``: live single bank rows nothing else holds
    (``merges.row_refusal``), from ``window_days`` before the split's date
    to ``merges.ROW_WINDOW_AFTER_DAYS`` after it (plan feeds post up to two
    weeks after an early deposit), nearest amount (to ``amount``, the leg
    the line books, when given) then nearest date first. The rows already
    settling this split's lines on that account come first,
    ``backing = true``."""
    from purser import merges

    tx = _load(session, tx_id)
    account = ledger_service.resolve_account(session, account_ref)
    if account.is_virtual:
        raise SplitError(f"{account.path} is a category; only an account line is backed")
    target = core.quantize(amount) if amount is not None else None
    after = max(window_days, merges.ROW_WINDOW_AFTER_DAYS)
    rows = list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                Transaction.id != tx.id,
                Transaction.date >= tx.date - timedelta(days=window_days),
                Transaction.date <= tx.date + timedelta(days=after),
                bank_lineage.chain_head_clause(),
                # A void's zero head settles no split line (decision 174).
                ~voids.voided_clause(),
            )
            .distinct()
        ).scalars()
    )
    eligible = [row for row in rows if merges.row_refusal(session, row, account) is None]
    settling: set[uuid.UUID] = set()
    for line in describe_lines(session, tx) if tx.split_account_id is not None else []:
        if line["kind"] == "account" and line.get("account_id") == account.id:
            settling.update(line.get("backing_ids", []))
    backing = [b for b in _load_rows(session, list(settling)).values()]
    backing.sort(key=lambda r: (r.date, str(r.id)))

    def leg(row: Transaction) -> Decimal:
        return core.quantize(
            Decimal(next(p.amount for p in row.postings if p.account_id == account.id))
        )

    def key(row: Transaction) -> tuple[Decimal, int, str]:
        distance = abs(leg(row) - target) if target is not None else Decimal(0)
        return distance, abs((row.date - tx.date).days), str(row.id)

    eligible.sort(key=key)

    def item(row: Transaction, *, is_backing: bool) -> dict[str, Any]:
        return {
            "id": str(row.id),
            "date": row.date,
            "amount": leg(row),
            "status": row.status,
            "payee": row.payee.label if row.payee else None,
            "description": row.description,
            "backing": is_backing,
            "exact": target is not None and leg(row) == target,
        }

    items = [item(b, is_backing=True) for b in backing] + [
        item(row, is_backing=False) for row in eligible[:limit]
    ]
    return {
        "account": str(account.path),
        "window_days": window_days,
        "amount": target,
        "candidates": items,
    }


def exact_backing(
    session: Session, tx: Transaction, account: Account, leg: Decimal, taken: set[uuid.UUID]
) -> list[uuid.UUID]:
    """The one bank row on ``account`` whose amount is exactly ``leg``, when
    exactly one is free near the row — else none. The "split like last
    time" card proposes it; it never guesses among several."""
    found = backing_candidates(
        session, tx_id=tx.id, account_ref=str(account.id), amount=leg, limit=CANDIDATES_MAX
    )
    exact = [
        uuid.UUID(c["id"])
        for c in found["candidates"]
        if c["exact"] and not c["backing"] and uuid.UUID(c["id"]) not in taken
    ]
    return exact if len(exact) == 1 else []


# ---------------------------------------------------------------------------
# The feed posts a pending backing row (decision 118)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# "Split like last time?" (decision 118)
# ---------------------------------------------------------------------------

# A new bank row is offered the payee's split whose amount is closest to its
# own, among the splits at most this old: a paycheck or a recurring bill split
# the same way (#1078). "Its
# payee" is the payee's ALIAS GROUP (decision 46's retroactive rename,
# ``rules.alias_group``), resolved when the sweep runs: a payroll the bank
# words three ways, consolidated under one friendly payee, is one payee
# here too, as it is for payee memory and transfer_link scopes (decision 130).
TEMPLATE_LOOKBACK_DAYS = 120
# Only rows this recent get a card, so a first pass over an imported history
# does not flood the inbox (the transfer_pair cards' rule, decision 102).
CARD_WINDOW_DAYS = 30
USER_ORIGINS = (core.Origin.HUMAN.value, core.Origin.AGENT.value)
# How far the two bank amounts may differ, as a share of the larger, for a
# split to be offered as the template (#1078): a paycheck that moves by a raise
# or some overtime still gets its card; a bonus or a reimbursement from the
# same payee, a multiple or a fraction of the paycheck, does not.
TEMPLATE_MAX_DIFFERENCE = Decimal("0.25")


def _payee_group(session: Session, payee_id: uuid.UUID) -> set[uuid.UUID]:
    """The payee and every payee aliased with it (``rules.alias_group``; the
    payee itself always, even on an alias chain longer than one hop)."""
    return {payee_id, *rules_service.alias_group(session, payee_id)}


def _live_split_heads() -> Any:
    return and_(
        Transaction.split_account_id.is_not(None),
        Transaction.status.in_(matching.MATCHABLE_STATUSES),
        Transaction.superseded_by.is_(None),
        bank_lineage.chain_head_clause(),
    )


def _close_enough(amount: Decimal, template_amount: Decimal) -> bool:
    """Whether a split of ``template_amount`` may be the template for a row of
    ``amount``: the same sign, and apart by at most TEMPLATE_MAX_DIFFERENCE
    of the larger."""
    if amount * template_amount <= 0:
        return False
    larger = max(abs(amount), abs(template_amount))
    return abs(amount - template_amount) <= TEMPLATE_MAX_DIFFERENCE * larger


def _template_for(session: Session, row: Transaction, own: Posting) -> Transaction | None:
    """Among the live splits on the row's account within the lookback, by any
    payee in its alias group, that a person or an agent made (a QIF import's
    split is history, not a habit), the one whose own-leg amount is closest to
    the row's, the newest on a tie (#1078); None when even that one is not
    close (``_close_enough``)."""
    assert row.payee_id is not None
    candidates = session.execute(
        select(Transaction)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .where(
            _live_split_heads(),
            Transaction.origin.in_(USER_ORIGINS),
            Transaction.payee_id.in_(_payee_group(session, row.payee_id)),
            Transaction.split_account_id == own.account_id,
            Transaction.id != row.id,
            Transaction.date <= row.date,
            Transaction.date >= row.date - timedelta(days=TEMPLATE_LOOKBACK_DAYS),
        )
        .order_by(Transaction.date.desc(), Transaction.created_at.desc(), Transaction.id)
    ).scalars()
    amount = Decimal(own.amount)
    best: tuple[Decimal, Transaction] | None = None
    for split in candidates:
        split_own = own_leg(split)
        if split_own is None:
            continue
        split_amount = Decimal(split_own.amount)
        # Newest first, so a tie keeps the newer split.
        if best is None or abs(split_amount - amount) < abs(best[0] - amount):
            best = (split_amount, split)
    if best is None or not _close_enough(amount, best[0]):
        return None
    return best[1]


def draft_lines_for(
    session: Session, row: Transaction, own: Posting, template: Transaction
) -> list[dict[str, Any]] | None:
    """The template's lines for ``row``: the amount difference goes to the
    largest category line; account lines keep their amounts and name the one
    exact backing row, when there is exactly one. None when the lines cannot
    add up (no category line to take a difference, or fewer than two lines
    left)."""
    template_own = own_leg(template)
    if template_own is None:
        return None
    lines = [dict(line) for line in describe_lines(session, template)]
    difference = core.quantize(Decimal(own.amount)) - core.quantize(Decimal(template_own.amount))
    if difference != 0:
        categories = [line for line in lines if line["kind"] == "category"]
        if not categories:
            return None
        largest = max(categories, key=lambda line: abs(line["amount"]))
        largest["amount"] = largest["amount"] + difference
        if largest["amount"] == 0:
            lines.remove(largest)
    if len(lines) < 2:
        return None
    taken: set[uuid.UUID] = set()
    out = []
    for line in lines:
        backing: list[uuid.UUID] = []
        if line["kind"] == "account":
            account = ledger_service.resolve_account(session, line["target"][1:-1])
            backing = exact_backing(session, row, account, -line["amount"], taken)
            taken.update(backing)
        out.append(
            {
                "target": line["target"],
                "amount": str(line["amount"]),
                "memo": line["memo"],
                "backing_ids": [str(i) for i in backing],
            }
        )
    return out


def _splittable_bank_rows(session: Session, since: Any) -> list[Transaction]:
    """Posted plain bank rows from the feed (their lineage starts at a
    downloaded row) that automation left as they came (no category a person or
    an agent chose), dated since ``since``, whose payee's alias group has a
    person's or an agent's split."""
    split_payees = session.execute(
        select(Transaction.payee_id)
        .where(_live_split_heads(), Transaction.origin.in_(USER_ORIGINS))
        .distinct()
    ).scalars()
    payees: set[uuid.UUID] = set()
    for payee_id in split_payees:
        if payee_id is not None:
            payees |= _payee_group(session, payee_id)
    if not payees:
        return []
    rows = list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                Transaction.status == core.Status.POSTED.value,
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                Transaction.date >= since,
                Transaction.payee_id.in_(payees),
                Transaction.origin.in_(
                    (core.Origin.IMPORT.value, core.Origin.RULE.value, core.Origin.SYSTEM.value)
                ),
                ~hand_entries.current_choice().exists(),
                bank_lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        ).scalars()
    )
    if not rows:
        return []
    roots = bank_lineage.lineage_roots(session, [r.id for r in rows])
    downloaded = set(
        session.execute(
            select(Transaction.id).where(
                Transaction.id.in_(set(roots.values())),
                Transaction.origin == core.Origin.IMPORT.value,
                Transaction.source_fetch_id.is_not(None),
            )
        ).scalars()
    )
    return [
        r
        for r in rows
        if roots[r.id] in downloaded and not ledger_service.has_system_leg(r.postings)
    ]


def _rejected_for_payee(session: Session, account_id: uuid.UUID, payee_id: uuid.UUID) -> bool:
    """A "never for this payee on this account" rejection holds for the
    payee's whole alias group, compared when the sweep runs: an alias made
    after the rejection still stops its rows."""
    return (
        session.execute(
            select(Suggestion.id)
            .where(
                Suggestion.kind == suggestions_service.KIND_SPLIT,
                Suggestion.status == suggestions_service.STATUS_REJECTED,
                Suggestion.reject_scope == "counterparty",
                Suggestion.subject_account_id == account_id,
                Suggestion.subject_payee_id.in_(_payee_group(session, payee_id)),
            )
            .limit(1)
        ).first()
        is not None
    )


def _still_splittable(session: Session, card: Suggestion) -> bool:
    draft = suggestions_service.SplitDraft.model_validate(card.draft)
    head_id = bank_lineage.current_rows(session, [draft.transaction_id])[draft.transaction_id]
    head = session.get(Transaction, head_id)
    if head is None or head.status != core.Status.POSTED.value or head.superseded_by is not None:
        return False
    if head.split_account_id is not None:
        return False
    if session.execute(
        select(Transaction.id).where(Transaction.reverses_id == head.id).limit(1)
    ).first():
        return False
    # A card made from a split whose amount is far from the row's (before
    # #1078 the newest split was copied whatever its amount) is withdrawn; a
    # schedule's card (decision 189) copies no split.
    if draft.template_amount is not None and not _close_enough(draft.amount, draft.template_amount):
        return False
    return own_leg(_load(session, head.id)) is not None


def _the_match_s_card(draft: suggestions_service.SplitDraft, expected_ids: set[str]) -> bool:
    """The card a confirmed match gave the row itself (decision 189, ``ask``):
    its schedule's lines, or the manual entry's (``template_id`` is the
    entry)."""
    return draft.schedule_id is not None or str(draft.template_id) in expected_ids


def withdraw_for_match(
    session: Session,
    posted_id: uuid.UUID,
    *,
    match_id: uuid.UUID,
    expected_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
) -> bool:
    """A confirmed match settled this bank row: its open "split like last
    time?" card is withdrawn (#1486, decision 412), as the row now takes
    what the match gives it. The match's own card (its schedule's or its
    manual entry's lines, decision 189) stays. The withdrawal names the
    match, so undoing the match opens the card again
    (:func:`reopen_after_unmatch`)."""
    root = bank_lineage.correction_roots(session, [posted_id])[posted_id]
    card = session.execute(
        select(Suggestion).where(
            Suggestion.fingerprint == suggestions_service.split_fingerprint(root),
            Suggestion.status == suggestions_service.STATUS_OPEN,
        )
    ).scalar_one_or_none()
    if card is None or _the_match_s_card(
        suggestions_service.SplitDraft.model_validate(card.draft), {str(expected_id)}
    ):
        return False
    return suggestions_service._close_card(
        session,
        card,
        status=suggestions_service.STATUS_WITHDRAWN,
        actor_token_id=actor_token_id,
        reason="matched",
        withdraw_context={"match_id": str(match_id)},
    )


def reopen_after_unmatch(
    session: Session, *, head: Transaction, match_id: uuid.UUID, actor_token_id: uuid.UUID | None
) -> bool:
    """Undoing a match opens again the split card confirming it withdrew
    (:func:`withdraw_for_match`), as "Not this one" does for a proposal: the
    row is what it was before the match. A card a person decided, or one
    withdrawn for another reason, stays as it is."""
    from purser.models import AuditLog

    root = bank_lineage.correction_roots(session, [head.id])[head.id]
    card = session.execute(
        select(Suggestion).where(
            Suggestion.fingerprint == suggestions_service.split_fingerprint(root),
            Suggestion.status == suggestions_service.STATUS_WITHDRAWN,
        )
    ).scalar_one_or_none()
    if card is None or card.subject_account_id is None:
        return False
    last = session.execute(
        select(AuditLog)
        .where(AuditLog.entity_id == card.id, AuditLog.action == "suggestion.withdraw")
        .order_by(*audit.latest_first())
        .limit(1)
    ).scalar_one_or_none()
    after = ((last.before_after or {}).get("after") or {}) if last is not None else {}
    if after.get("reason") != "matched" or after.get("match_id") != str(match_id):
        return False
    suggestions_service._reopen(
        session,
        card,
        draft=card.draft,
        evidence=card.evidence,
        confidence=card.confidence,
        subject_account_id=card.subject_account_id,
        subject_payee_id=card.subject_payee_id,
        counterparty_account_id=card.counterparty_account_id,
        actor_token_id=actor_token_id,
    )
    return True


def sync_split_suggestions(
    session: Session, *, actor_token_id: uuid.UUID | None = None
) -> dict[str, int]:
    """Propose "split like last time?" for each new bank row whose payee's
    (alias group's) splits on that account include one a person or an agent
    made whose amount is close to the row's (``_template_for``), and withdraw
    open cards whose row was split, linked, corrected or voided since, or
    whose template is not close. Runs after every feed import and in the daily matching job; never
    writes to the ledger (decision 118: a split is never automatic)."""
    from purser import clock

    stats = {"split_cards_created": 0, "split_cards_withdrawn": 0}
    open_cards = list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions_service.KIND_SPLIT,
                Suggestion.status == suggestions_service.STATUS_OPEN,
            )
        ).scalars()
    )
    # A card on a row a confirmed match settled goes too, unless it is the
    # match's own (#1486, decision 412): a sweep that raced a confirm, a
    # match carried to the row, a card open before this rule.
    drafts = {c.id: suggestions_service.SplitDraft.model_validate(c.draft) for c in open_cards}
    heads = bank_lineage.current_rows(session, [d.transaction_id for d in drafts.values()])
    head_rows = {
        t.id: t
        for t in session.scalars(select(Transaction).where(Transaction.id.in_(set(heads.values()))))
    }
    confirmed = {
        row_id: {str(m.expected_id): m.id for m in matches if m.state == "confirmed"}
        for row_id, matches in matching._live_matches_on_lineage(
            session, list(head_rows.values())
        ).items()
    }
    for card in open_cards:
        settling = confirmed.get(heads[drafts[card.id].transaction_id], {})
        if settling and not _the_match_s_card(drafts[card.id], set(settling)):
            if suggestions_service._close_card(
                session,
                card,
                status=suggestions_service.STATUS_WITHDRAWN,
                actor_token_id=actor_token_id,
                reason="matched",
                withdraw_context={"match_id": str(next(iter(settling.values())))},
            ):
                stats["split_cards_withdrawn"] += 1
            continue
        if not _still_splittable(session, card) and suggestions_service._close_card(
            session,
            card,
            status=suggestions_service.STATUS_WITHDRAWN,
            actor_token_id=actor_token_id,
            reason="no_longer_splittable",
        ):
            stats["split_cards_withdrawn"] += 1
    since = clock.ledger_today() - timedelta(days=CARD_WINDOW_DAYS)
    rows = _splittable_bank_rows(session, since)
    # A row a confirmed match settled takes what the match gives it: no
    # card of its own (#1486, decision 412).
    settled = {
        row_id
        for row_id, matches in matching._live_matches_on_lineage(session, rows).items()
        if any(m.state == "confirmed" for m in matches)
    }
    rows = [r for r in rows if r.id not in settled]
    roots = bank_lineage.correction_roots(session, [r.id for r in rows])
    for row in rows:
        fingerprint = suggestions_service.split_fingerprint(roots[row.id])
        if session.execute(
            select(Suggestion.id).where(Suggestion.fingerprint == fingerprint)
        ).first():
            continue
        own = own_leg(row)
        if own is None or row.payee_id is None:
            continue
        if _rejected_for_payee(session, own.account_id, row.payee_id):
            continue
        template = _template_for(session, row, own)
        if template is None:
            continue
        lines = draft_lines_for(session, row, own, template)
        if lines is None:
            continue
        template_own = own_leg(template)
        assert template_own is not None
        draft = suggestions_service.SplitDraft.model_validate(
            {
                "transaction_id": str(row.id),
                "template_id": str(template.id),
                "account": str(own.account.path),
                "date": row.date.isoformat(),
                "amount": str(core.quantize(Decimal(own.amount))),
                "template_amount": str(core.quantize(Decimal(template_own.amount))),
                "payee": row.payee.label if row.payee else None,
                "lines": lines,
            }
        )
        _, created = suggestions_service._create_once(
            session,
            kind=suggestions_service.KIND_SPLIT,
            draft=draft.stored(),
            source=suggestions_service.SOURCE_DETECTED,
            fingerprint=fingerprint,
            subject_account_id=own.account_id,
            subject_payee_id=row.payee_id,
            counterparty_account_id=None,
            evidence={
                "occurrences": [
                    {
                        "date": template.date.isoformat(),
                        "amount": str(core.quantize(Decimal(template_own.amount))),
                    }
                ]
            },
            confidence=None,
            detector=suggestions_service.SPLIT_DETECTOR,
            detector_version=1,
            actor_token_id=actor_token_id,
            event_payload={"transaction_id": str(row.id), "template_id": str(template.id)},
        )
        if created:
            stats["split_cards_created"] += 1
    return stats
