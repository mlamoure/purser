"""Apply or undo the categorization carried by an established bank-row replacement."""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from purser import hand_entries
from purser.db import id_in
from purser.ledger.accounts import closed_account_path
from purser.ledger.errors import LedgerError, closed_account
from purser.models import Account, ApiToken, AuditLog, Merge, Payee, Posting, Transaction

if TYPE_CHECKING:
    from purser.matching import LiveMatch
    from purser.models import Match
    from purser.schedule_lines import Line, Placement


class ClosedSplitSettlement(LedgerError):
    """Changing a split settlement would write to a closed account."""


def _source_merges(session: Session, source: Transaction) -> list[Merge]:
    from purser import lineage, merges

    if source.split_account_id is None:
        return []
    root = lineage.correction_roots(session, [source.id])[source.id]
    return list(
        {
            record.id: record for _, record in merges.live_entries(session, [root]).get(root, [])
        }.values()
    )


def has_closed_settlement(session: Session, source: Transaction) -> bool:
    ids = {record.account_id for record in _source_merges(session, source)}
    return closed_account_path(session, ids) is not None


def _require_open_split_destinations(session: Session, ids: Collection[uuid.UUID]) -> None:
    closed_path = closed_account_path(session, ids)
    if closed_path is not None:
        raise ClosedSplitSettlement(closed_account(closed_path))


def require_open_reopened_entry(session: Session, entry: Transaction) -> None:
    """Reopening a replaced row writes its original real postings again."""
    _require_open_split_destinations(
        session, {p.account_id for p in entry.postings if not p.account.is_virtual}
    )


def release_source_merges(session: Session, source: Transaction) -> None:
    """An account line that did not carry releases its complete settlement."""
    from purser import merges

    records = _source_merges(session, source)
    _require_open_split_destinations(session, {record.account_id for record in records})
    for record in records:
        merges._unmerge_broken(session, record)


def _settling_row(session: Session, bank_row: Transaction) -> Transaction | None:
    """:func:`_settling_rows` for one row."""
    return _settling_rows(session, [bank_row])[bank_row.id]


def _settling_rows(
    session: Session, bank_rows: Collection[Transaction]
) -> dict[uuid.UUID, Transaction | None]:
    """The live row that carries each bank row's bank line: the row itself,
    or for a corrected original (a proposal decided after the categorize
    pass corrected its row, #824 round 3) the chain's current row, which
    takes the category while the match stays on the original. None when the
    line has no live row."""
    posted = [row.id for row in bank_rows if row.status == "posted"]
    corrected = (
        set(
            session.scalars(
                select(Transaction.reverses_id).where(id_in(Transaction.reverses_id, posted))
            )
        )
        if posted
        else set()
    )
    current: dict[uuid.UUID, uuid.UUID] = {}
    heads: dict[uuid.UUID, Transaction] = {}
    if corrected:
        from purser import lineage

        current = lineage.current_rows(session, [i for i in posted if i in corrected])
        heads = {
            tx.id: tx
            for tx in session.scalars(
                select(Transaction)
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
                .where(id_in(Transaction.id, set(current.values())))
            )
        }
    out: dict[uuid.UUID, Transaction | None] = {}
    for bank_row in bank_rows:
        row: Transaction | None = bank_row
        if bank_row.id in current:
            row = heads.get(current[bank_row.id])
            if row is bank_row:
                row = None
        if row is not None and (
            row.status not in ("pending", "posted") or row.superseded_by is not None
        ):
            row = None
        out[bank_row.id] = row
    return out


def unfed_side(entry: Transaction) -> Posting | None:
    """The leg of a plain two-account ``entry`` (a transfer, no category leg,
    not a split) on an account with no bank feed, when exactly one leg is
    (``hand_entries.feed_on_one_side``, the "would lose a side" test of
    decisions 177 and 223): that account never sends a bank row of its own,
    so the other account's one-sided bank row is the transfer's only receipt
    (#1299). With a feed on both accounts the matched row waits for its
    counterpart instead (decision 65); with none, nothing settles it from a
    feed."""
    legs = [p for p in entry.postings if not p.account.is_virtual]
    if entry.split_account_id is not None or len(entry.postings) != 2 or len(legs) != 2:
        return None
    if legs[0].amount != -legs[1].amount:
        return None
    if not hand_entries.feed_on_one_side(legs[0].account, legs[1].account):
        return None
    return legs[1] if hand_entries.sends_own_rows(legs[0].account) else legs[0]


def receipt_target(entry: Transaction, bank_row: Transaction) -> Account | None:
    """The account a one-sided ``bank_row`` becomes a transfer to when it
    settles ``entry`` (#1299): the entry's account with no feed, when the
    row is flat, on the entry's fed account in the same direction and
    currency, and the unfed account is open. None for every other pair."""
    unfed = unfed_side(entry)
    legs = hand_entries.flat_category(bank_row)
    if unfed is None or legs is None:
        return None
    real = legs[0]
    fed = next(p for p in entry.postings if p is not unfed)
    if (
        real.account_id != fed.account_id
        or (real.amount > 0) != (fed.amount > 0)
        or real.currency.strip() != unfed.currency.strip()
        or unfed.account.closed_at is not None
    ):
        return None
    return unfed.account


def _take_transfer(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    match: "Match",
    previous_receipt: Transaction | None = None,
) -> Transaction | None:
    """Settle a transfer to an account with no feed by its fed account's
    one-sided bank row (#1299, decisions 250 and 303): the bank row becomes
    the transfer, its category leg moved to the unfed account, so both
    accounts keep their side at the bank's amount. A pending row in place, a
    posted one by reversal and a transfer-shaped replacement (as the
    ``[account]`` sugar converts one), audited ``transaction.categorize``
    with the category it carried before, so undoing the match gives it back
    (``undo``). Applied whoever chose the row's category: confirming the
    match says this row is that transfer (the matcher does not settle such a
    row on its own, ``matching._awaits_scheduled_bank_pair``).

    ``previous_receipt`` is the pending this posted row carries the match on
    from (``matching._carry_to_successor``): the category the pending had
    before the match converted it is the one Undo gives back, and a payee a
    person chose on it carries onto this row, as on the flat path."""
    from purser import audit, balances, transfers
    from purser import ledger as ledger_service
    from purser.core import ledger as core
    from purser.ledger.tx_create import _actor_origin

    row = _settling_row(session, bank_row)
    target = receipt_target(entry, row) if row is not None else None
    if row is None or target is None:
        return None
    legs = hand_entries.flat_category(row)
    assert legs is not None  # receipt_target read a flat row
    real, category_leg = legs
    given = hand_entries._entry_provenance(session, entry, match)
    if given is None:
        token = session.get(ApiToken, match.decided_by) if match.decided_by else None
        given = ({"match_id": str(match.id)}, token, _actor_origin(token))
    provenance, token, origin = given
    kind, decided = hand_entries._category_choice(session, row)
    previous_source = hand_entries.SOURCE_PERSON if kind == "kept" else kind
    if decided is not None and decided.action == "transaction.categorize":
        previous_source = ((decided.before_after or {}).get("after") or {}).get("source")
    earlier: dict[str, Any] = {
        "previous_category_id": str(category_leg.account_id),
        "previous_category": str(category_leg.account.path),
        "previous_source": previous_source,
    }
    payee = None
    if previous_receipt is not None:
        pending_conversion = match_conversion(session, previous_receipt, match.id)
        if pending_conversion is not None:
            given_before = (pending_conversion.before_after or {}).get("after") or {}
            earlier = {key: given_before.get(key) for key in earlier}
        if (
            hand_entries.payee_chosen_by_person(session, previous_receipt)
            and previous_receipt.payee_id != row.payee_id
        ):
            # "" when the person took it off.
            payee = previous_receipt.payee.name if previous_receipt.payee else ""
    provenance = {**provenance, **earlier, "transfer_account_id": str(target.id)}
    amount = Decimal(real.amount)
    if row.status == "posted":
        specs = core.expand_transfer(
            from_account_id=real.account_id if amount < 0 else target.id,
            to_account_id=target.id if amount < 0 else real.account_id,
            amount=abs(amount),
            currency=real.currency.strip(),
        )
        converted = ledger_service.reverse_and_replace_with_specs(
            session,
            tx=row,
            token=token,
            replacement_specs=specs,
            payee_name=payee,
            origin=origin,
            action="transaction.categorize",
            audit_extra={
                **provenance,
                "category": f"[{target.path}]",
                **({"payee": payee or None} if payee is not None else {}),
            },
        )
    else:
        ledger_service.lock_rows(session, [row])
        before = {"category": str(category_leg.account.path)}
        category_leg.account = target  # relationship, not FK (expire_on_commit=False)
        if payee is not None:
            row.payee = ledger_service.resolve_payee(session, payee) if payee else None
        session.flush()
        balances.mark_dirty(session, row.date)  # the unfed account gains this row
        audit.record(
            session,
            actor_token_id=token.id if token is not None else None,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=row.id,
            before=before,
            after={"category": f"[{target.path}]", **provenance},
        )
        converted = row
    # Which side is the bank's own (``transfers._converted_bank_lines``): the
    # fed side is backed by this row, the unfed side waits for nothing.
    transfers._emit_converted(
        session, transfer=converted, own_account_id=real.account_id, target=target
    )
    return converted


def match_conversion(session: Session, row: Transaction, match_id: uuid.UUID) -> AuditLog | None:
    """The audit row of ``_take_transfer`` for ``match_id`` when it is still
    the latest change to ``row``'s legs (an edit of another field, or one
    that was undone, does not count): the record ``undo`` restores the
    earlier category from. None when the row was never so converted, or
    someone changed it since."""
    for entry in hand_entries.line_history(session, row):
        if entry.action in hand_entries._GIVES_BACK:
            continue
        change = entry.before_after or {}
        after = change.get("after") or {}
        if entry.action != "transaction.categorize" and hand_entries._posting_accounts(
            change.get("before")
        ) == hand_entries._posting_accounts(after):
            continue
        if (
            entry.action == "transaction.categorize"
            and after.get("match_id") == str(match_id)
            and "transfer_account_id" in after
        ):
            return entry
        return None
    return None


def carried_conversion(
    session: Session, pending: Transaction, live: "LiveMatch | None"
) -> dict[str, Any] | None:
    """What a posted row converted from ``pending`` by the feed records when
    ``live``'s match had converted the pending (#1299): that conversion's
    provenance, so ``match_conversion`` finds this match's conversion on the
    posted row and Undo gives back the category the pending had. None
    otherwise."""
    if live is None or live.match.state != "confirmed":
        return None
    converted = match_conversion(session, pending, live.match.id)
    if converted is None:
        return None
    after = (converted.before_after or {}).get("after") or {}
    return {key: value for key, value in after.items() if key not in ("category", "payee")}


def match_converted(session: Session, match: "Match") -> bool:
    """Whether ``_take_transfer`` converted a bank row for ``match``, on any
    row of its bank line (the pending, or the posted row it carried to)."""
    from purser import lineage

    line = {
        match.posted_id,
        *lineage.ancestry(session, [match.posted_id])[match.posted_id],
        lineage.current_rows(session, [match.posted_id])[match.posted_id],
    }
    for entry in session.scalars(
        select(AuditLog).where(
            AuditLog.action == "transaction.categorize",
            or_(AuditLog.entity_id.in_(line), AuditLog.replacement_id.in_(line)),
        )
    ):
        after = (entry.before_after or {}).get("after") or {}
        if after.get("match_id") == str(match.id) and "transfer_account_id" in after:
            return True
    return False


def refuse_linked_conversion(session: Session, match: "Match") -> None:
    """Refuse to undo a match whose bank row became a transfer (#1299) while
    the transfer carries a row a person or the auto-link pass joined to it
    (a deposit on the account with no feed, decision 196): giving the row its
    category back would leave that row voided into nothing. The person
    unlinks it first, as for recategorizing any transfer with linked rows
    (``transfers.convert_to_category``). The caller holds the bank line."""
    from purser import lineage, transfers

    head_id = lineage.current_rows(session, [match.posted_id])[match.posted_id]
    if transfers.has_linked_originals(session, head_id) and match_converted(session, match):
        raise LedgerError("unlink this transfer first — it carries linked bank transactions")


def _give_back_transfer(
    session: Session, *, head: Transaction, match: "Match", actor_token_id: uuid.UUID | None
) -> Transaction | None:
    """``undo`` for a row ``_take_transfer`` made a transfer: its leg on the
    unfed account goes back to the category it had before, pending in place,
    posted by reversal and replacement of origin ``rule``, audited
    ``transaction.categorize`` with ``restored: true``. None when it was not
    so converted for this match, someone changed it since, or either account
    has closed (closed accounts are read-only)."""
    from purser import audit, balances, transfers
    from purser import ledger as ledger_service
    from purser.core import ledger as core

    decided = match_conversion(session, head, match.id)
    if decided is None or transfers.has_linked_originals(session, head.id):
        # A transfer carrying a joined row stays one (``refuse_linked_conversion``).
        return None
    given = (decided.before_after or {}).get("after") or {}
    target_id = uuid.UUID(given["transfer_account_id"])
    unfed = next((p for p in head.postings if p.account_id == target_id), None)
    real = next((p for p in head.postings if p.account_id != target_id), None)
    previous = session.get(Account, uuid.UUID(given["previous_category_id"]))
    if (
        unfed is None
        or real is None
        or previous is None
        or real.account.closed_at is not None
        or unfed.account.closed_at is not None
    ):
        return None
    token = session.get(ApiToken, actor_token_id) if actor_token_id is not None else None
    provenance: dict[str, Any] = {
        "source": given.get("previous_source") or hand_entries.SOURCE_MATCH_UNDONE,
        "restored": True,
        "match_id": str(match.id),
        "reason": "the match that made this row a transfer was undone",
    }
    if head.status == "posted":
        specs = core.expand_flat(
            account_id=real.account_id,
            category_id=previous.id,
            amount=core.quantize(Decimal(real.amount)),
            currency=real.currency.strip(),
        )
        return ledger_service.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=token,
            replacement_specs=specs,
            origin=core.Origin.RULE,
            action="transaction.categorize",
            audit_extra={**provenance, "category": str(previous.path)},
        )
    ledger_service.lock_rows(session, [head])
    before = {"category": f"[{unfed.account.path}]"}
    unfed.account = previous  # relationship, not FK (expire_on_commit=False)
    session.flush()
    balances.mark_dirty(session, head.date)  # the unfed account loses this row
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=head.id,
        before=before,
        after={"category": str(previous.path), **provenance},
    )
    return head


@dataclass(frozen=True)
class _Taking:
    """The live ``bank_row`` that takes ``entry``'s categorization, and whose
    choice decides it. ``kind`` and ``decided``: a person's category on the
    row itself (``hand_entries._category_choice``). ``chosen``: one on the
    pending it posted from. ``category``: the entry's own, None when it gives
    none or is a split (``explicit_split``, with its ``lines``)."""

    bank_row: Transaction
    real: Posting
    bank_category: Posting
    category: Account | None
    explicit_split: bool
    lines: "list[Line]"
    kind: str | None
    decided: AuditLog | None
    chosen: tuple[Transaction, AuditLog, Account] | None


def _takings(
    session: Session,
    pairs: Collection[tuple[Transaction, Transaction]],
    *,
    settles: bool,
    gives_category: bool = True,
    described: dict[uuid.UUID, list[dict[str, Any]]] | None = None,
) -> list[_Taking | None]:
    """The reads ``take`` and ``preview`` decide on for each (entry, bank
    row), writing nothing, in a number of reads that does not grow with the
    pairs. None: the bank row takes nothing. ``settles``: a match settles the
    entry (else a pending carries to its posted row). ``described``: the
    split entries' ``splits.describe_lines_many``, when the caller read it."""
    from purser import schedule_lines, splits
    from purser.categorize import UNCATEGORIZED_PATHS

    entry_legs = {entry.id: hand_entries.flat_category(entry) for entry, _ in pairs}
    lines = schedule_lines.entry_lines_many(
        session, [entry for entry, _ in pairs if entry_legs[entry.id] is None], described
    )
    settling = _settling_rows(session, [bank_row for _, bank_row in pairs])
    choices = hand_entries._category_choices(
        session, [row for row in settling.values() if row is not None]
    )
    pending: dict[uuid.UUID, tuple[Transaction, AuditLog]] = {}
    if settles:
        undecided = {
            row.id: row
            for entry, bank_row in pairs
            if entry_legs[entry.id] is not None
            and (row := settling[bank_row.id]) is not None
            and hand_entries.flat_category(row) is not None
            and choices[row.id][0] is None
        }
        pending = hand_entries._pending_choices(session, undecided.values())

    def taking(entry: Transaction, bank_row: Transaction) -> _Taking | None:
        legs = entry_legs[entry.id]
        category: Account | None = None
        if legs is None:
            entry_real = splits.own_leg(entry)
            if entry_real is None or not lines[entry.id]:
                return None
        else:
            entry_real, entry_category = legs
            if gives_category and not (
                entry_category.account.path in UNCATEGORIZED_PATHS and entry.schedule_id is None
            ):
                category = entry_category.account
        row = settling[bank_row.id]
        bank_legs = hand_entries.flat_category(row) if row is not None else None
        if row is None or bank_legs is None:
            return None  # a transfer, a split, a trade's cash: not a category to move
        real, bank_category = bank_legs
        if real.account_id != entry_real.account_id or real.account.closed_at is not None:
            return None
        if category is not None and real.currency.strip() != category.currency.strip():
            return None
        kind, decided = choices[row.id]
        chosen = None
        if kind is None and legs is not None and row.id in pending:
            pending_legs = hand_entries.flat_category(pending[row.id][0])
            assert pending_legs is not None  # hand_entries._category_choices read a category leg
            chosen = (*pending[row.id], pending_legs[1].account)
        return _Taking(
            row,
            real,
            bank_category,
            category,
            legs is None,
            lines.get(entry.id, []),
            kind,
            decided,
            chosen,
        )

    return [taking(entry, bank_row) for entry, bank_row in pairs]


def preview(
    session: Session,
    pairs: Collection[tuple[Transaction, Transaction]],
    *,
    described: dict[uuid.UUID, list[dict[str, Any]]],
    difference: Account | None = None,
) -> "list[tuple[Account | None, Placement | None]]":
    """What confirming a proposed match of each (entry, bank row) makes of its
    bank row now (decision 426), writing and locking nothing: the category it
    is recorded in, or the lines of its split. With ``Placement.ask`` both:
    the row takes the category and its split card proposes the lines. Neither
    when the match changes no category (a transfer, a row already split).
    ``described``: the split entries' ``splits.describe_lines_many``.
    ``difference``: the category named for the difference (decision 493)."""
    from purser import schedule_lines
    from purser.categorize import UNCATEGORIZED_PATHS

    given = [
        (entry, bank_row)
        for entry, bank_row in pairs
        if unfed_side(entry) is None and hand_entries.gives_categorization(entry)
    ]
    takings = {
        (entry.id, bank_row.id): (entry, taking)
        for (entry, bank_row), taking in zip(
            given, _takings(session, given, settles=True, described=described), strict=True
        )
        if taking is not None
    }
    with_lines = {
        key: (entry, taking.bank_row, taking.lines)
        for key, (entry, taking) in takings.items()
        if taking.kind is None
        and taking.chosen is None
        and (entry.schedule_id is not None or taking.explicit_split)
    }
    made = dict(
        zip(
            with_lines,
            schedule_lines.preview(session, with_lines.values(), chosen=difference),
            strict=True,
        )
    )

    def previewed(
        key: tuple[uuid.UUID, uuid.UUID],
    ) -> "tuple[Account | None, Placement | None]":
        if key not in takings:
            return None, None
        _, taking = takings[key]
        own = taking.bank_category.account
        if taking.kind is not None:
            return own, None
        category, placement = taking.category, None
        if taking.chosen is not None:
            category = taking.chosen[2]
            if taking.real.currency.strip() != category.currency.strip():
                return own, None
        result = made.get(key)
        if isinstance(result, Account):
            category = result
        elif result is not None:
            if not result.ask:
                return None, result
            placement = result
        if category is None or category.path in UNCATEGORIZED_PATHS:
            category = own
        return category, placement

    return [previewed((entry.id, bank_row.id)) for entry, bank_row in pairs]


def take(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    match: "Match | None" = None,
    previous_receipt: Transaction | None = None,
) -> Transaction | None:
    """Carry a linked pending, manual transaction or occurrence onto its bank row.

    Identification and status changes belong to the caller. The bank's
    original amount and date stay on the kept row. The audit records any
    earlier category and payee so the match can restore them.
    """
    from purser import audit, schedule_lines, splits
    from purser import ledger as ledger_service
    from purser.categorize import UNCATEGORIZED_PATHS
    from purser.core import ledger as core

    if match is not None and (
        match.state != "confirmed"
        or match.expected_id != entry.id
        or match.posted_id != bank_row.id
    ):
        raise splits.SplitError(
            "a replacement applies only to the bank transaction of its confirmed match"
        )
    if match is not None:
        from purser import clearing, memos, tags

        # The bank row keeps its identity and takes the entry's memo (its own,
        # else its schedule's) when it has none (decision 413); undo gives it back.
        memos.carry(
            session,
            source=entry,
            survivor=bank_row,
            token_id=match.decided_by,
            reason={"match_id": str(match.id)},
        )
        tags.carry(
            session,
            source=entry,
            survivor=bank_row,
            token_id=match.decided_by,
            reason={"match_id": str(match.id)},
        )
        clearing.carry_marks(session, source=entry, survivor=bank_row, token_id=match.decided_by)

    if match is not None and unfed_side(entry) is not None:
        return _take_transfer(
            session, entry=entry, bank_row=bank_row, match=match, previous_receipt=previous_receipt
        )
    provenance: dict[str, Any]
    own_payee = hand_entries.payee_chosen_by_person(session, entry)
    if match is None:
        source = hand_entries.category_source(session, entry)
        if (
            entry.split_account_id is None
            and not own_payee
            and source not in (*hand_entries.PERSON_SOURCES, "ai")
        ):
            return None
        provenance = {
            "source": source or hand_entries.SOURCE_PERSON,
            "pending_id": str(entry.id),
            "reason": f"the categorization of the pending row {entry.id}",
        }
        # Lines or a category a match gave the pending are still that match's
        # on the posted row, so undoing it finds them here.
        latest = None
        if entry.split_account_id is not None:
            latest = schedule_lines._latest_lines_change(session, entry)
        elif source in hand_entries.ENTRY_SOURCES:
            latest = hand_entries._category_choice(session, entry)[1]
        if latest is not None:
            prior = (latest.before_after or {}).get("after") or {}
            if prior.get("match_id"):
                provenance.update(
                    {
                        key: value
                        for key, value in prior.items()
                        if key
                        in (
                            "source",
                            "match_id",
                            "hand_entry_id",
                            "schedule_id",
                            "occurrence_id",
                            "source_held",
                        )
                    }
                )
        token = None
        origin = core.Origin.RULE
    else:
        given = hand_entries._entry_provenance(session, entry, match)
        if given is None:
            return None
        provenance, token, origin = given
    (taking,) = _takings(
        session,
        [(entry, bank_row)],
        settles=match is not None,
        gives_category=match is not None or source in (*hand_entries.PERSON_SOURCES, "ai"),
    )
    if taking is None:
        return None
    bank_row, real, bank_category = taking.bank_row, taking.real, taking.bank_category
    category, explicit_split = taking.category, taking.explicit_split
    kind, decided, chosen = taking.kind, taking.decided, taking.chosen
    # What undoing the match gives back (decision 189): the category the row
    # carries now and the source automation recorded for it.
    previous_source = hand_entries.SOURCE_PERSON if kind == "kept" else kind
    if decided is not None and decided.action == "transaction.categorize":
        previous_source = ((decided.before_after or {}).get("after") or {}).get("source")
    previous_category = bank_category.account
    if explicit_split and match is not None and previous_receipt is not None:
        # A category chosen on the pending receipt follows it when it posts.
        # The split covered that choice, so carry it as the category Undo restores.
        prior_split = schedule_lines.split_by(session, previous_receipt, match) or {}
        if prior_split.get("previous_source") in hand_entries.PERSON_SOURCES:
            pending_choice = session.get(Account, uuid.UUID(prior_split["previous_category_id"]))
            if pending_choice is not None:
                previous_category = pending_choice
                previous_source = prior_split["previous_source"]
    provenance = {
        **provenance,
        "previous_category_id": str(previous_category.id),
        "previous_category": str(previous_category.path),
        "previous_source": previous_source,
    }
    carries_payee = match is not None or own_payee or provenance.get("match_id") is not None
    payee = entry.payee.name if carries_payee and entry.payee else None
    if match is None and own_payee and entry.payee is None:
        payee = ""  # taken off on the pending, so off on its posted row
    if hand_entries.payee_chosen_by_person(session, bank_row):
        payee = None
    prior_name = bank_row.payee.name if bank_row.payee else None
    if payee == (prior_name or ""):
        payee = None
    if payee is not None:
        provenance["previous_payee_id"] = str(bank_row.payee_id) if bank_row.payee_id else None
    if kind is not None:
        if payee is None:
            return None
        category = bank_category.account
        provenance["source"] = previous_source
    if chosen is not None:
        # A person's choice on the pending this row posted from is theirs
        # for this row too: it wins over the entry's, and the row records it
        # as the person's, by the person.
        pending, choice, category = chosen
        if choice.actor_token_id is not None:
            token = session.get(ApiToken, choice.actor_token_id)
        if token is not None:
            from purser.ledger.tx_create import _actor_origin

            origin = _actor_origin(token)
        provenance = {
            "source": hand_entries.SOURCE_PERSON,
            "pending_id": str(pending.id),
            **{k: v for k, v in provenance.items() if k.endswith("_id")},
            "reason": f"the category chosen on the pending row {pending.id}",
        }
        if real.currency.strip() != category.currency.strip():
            return None
    elif kind is None and (entry.schedule_id is not None or explicit_split):
        split = schedule_lines.settle(
            session,
            entry=entry,
            bank_row=bank_row,
            lines=taking.lines,
            token=token,
            provenance=provenance,
            payee=payee,
            chosen=(
                session.get(Account, match.difference_account_id)
                if match is not None and match.difference_account_id is not None
                else None
            ),
        )
        if isinstance(split, Transaction):
            return split
        if isinstance(split, Account):
            category = split
    if category is None or category.path in UNCATEGORIZED_PATHS:
        if payee is None:
            return None
        category = bank_category.account
        provenance["source"] = previous_source
    # A person's own choice on the pending, not a match's or automation's: the
    # posted row may have another identity, so it is recorded for it too.
    if kind is None and (
        chosen is not None
        or (
            match is None
            and hand_entries._category_choice(session, entry)[0] == hand_entries.SOURCE_PERSON
        )
    ):
        hand_entries.keep_choice(session, bank_row, category)
    if bank_category.account_id == category.id and payee is None:
        # The row already carries the person's category, by automation's
        # hand: no ledger write, but the choice is recorded as theirs (#824
        # round 4). Without this record the row's latest categorization
        # stays automation's, and a rule's apply-history would replace it.
        audit.record(
            session,
            actor_token_id=token.id if token is not None else None,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=bank_row.id,
            before={"category": category.path},
            after={"category": category.path, "provenance_only": True, **provenance},
        )
        return None
    if bank_row.status == "posted":
        specs = core.expand_flat(
            account_id=real.account_id,
            category_id=category.id,
            amount=core.quantize(Decimal(real.amount)),
            currency=real.currency.strip(),
        )
        return ledger_service.reverse_and_replace_with_specs(
            session,
            tx=bank_row,
            token=token,
            replacement_specs=specs,
            payee_name=payee,
            origin=origin,
            action="transaction.categorize",
            audit_extra={**provenance, "category": category.path},
        )
    ledger_service.lock_rows(session, [bank_row])
    before = {
        "category": bank_category.account.path,
        **({"payee": prior_name} if payee is not None else {}),
    }
    bank_category.account = category  # relationship, not FK (expire_on_commit=False)
    if payee is not None:
        bank_row.payee = ledger_service.resolve_payee(session, payee) if payee else None
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token is not None else None,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=bank_row.id,
        before=before,
        after={
            "category": category.path,
            **({"payee": payee or None} if payee is not None else {}),
            **provenance,
        },
    )
    return bank_row


def undo(
    session: Session,
    *,
    match: "Match",
    actor_token_id: uuid.UUID | None,
    reopened: Transaction | None = None,
) -> Transaction | None:
    """Undoing ``match`` gives its bank row back what the match changed: the
    category or lines, and the payee. Each is decided on its own, and one a
    person or an agent chose stays (decision 450): the category or lines by
    ``_give_back_category``, ``_give_back_transfer`` or
    ``schedule_lines.give_back``, the payee by ``_earlier_payee``. Both go
    back in one write when both do.

    Nothing is given back when the line's row is no longer live (voided,
    taken back by the bank). The caller holds the bank line
    (``matching.lock_bank_line``) before the match row, the lock order, so
    what is read here is what is written. Returns the row that carries the
    bank line now, or None when nothing changed in the ledger."""
    from purser import ledger as ledger_service
    from purser import lineage, merges, schedule_lines, splits

    head_id = lineage.current_rows(session, [match.posted_id])[match.posted_id]
    head = session.get(Transaction, head_id)
    if head is None:
        return None
    if head.status == "void" and reopened is not None and reopened.split_account_id is not None:
        held_source_lines = schedule_lines.source_held_for_match(session, head, match)
        if held_source_lines:
            clearing = ledger_service.split_clearing_account(session)
            token = session.get(ApiToken, actor_token_id) if actor_token_id is not None else None
            moves = [
                (
                    clearing.id,
                    uuid.UUID(line["account_id"]),
                    -Decimal(line["amount"]),
                    line["memo"],
                )
                for line in held_source_lines
            ]
            _require_open_split_destinations(session, {target for _, target, _, _ in moves})
            merges._repoint_split(
                session,
                head=reopened,
                moves=moves,
                token=token,
                action="merge.restore_split_entries",
                audit_extra={"match_id": str(match.id)},
            )
    if head.status not in ("pending", "posted") or head.superseded_by is not None:
        return None
    schedule_lines.withdraw_card(session, head=head, match=match, actor_token_id=actor_token_id)
    # The split card confirming the match withdrew comes back (#1486).
    splits.reopen_after_unmatch(
        session, head=head, match_id=match.id, actor_token_id=actor_token_id
    )
    payee = _earlier_payee(session, head=head, match=match)
    if head.split_account_id is not None:
        # A schedule's split takes its own way back (decision 189).
        row = schedule_lines.give_back(
            session,
            head=head,
            match=match,
            actor_token_id=actor_token_id,
            payee=payee,
            reopened=reopened,
        )
    elif hand_entries.flat_category(head) is None:
        # A transfer: only one this match made of the bank row has a
        # category to give back (#1299), and such a match gives no payee.
        row = _give_back_transfer(session, head=head, match=match, actor_token_id=actor_token_id)
    else:
        row = _give_back_category(
            session, head=head, match=match, actor_token_id=actor_token_id, payee=payee
        )
    if row is None and payee is not None:
        return _give_back_payee(
            session, head=head, match=match, actor_token_id=actor_token_id, payee=payee
        )
    return row


def _earlier_payee(session: Session, *, head: Transaction, match: "Match") -> str | None:
    """The payee undoing ``match`` gives back to ``head``: the name the row
    had before the match gave it the entry's ("" for none), as the match's
    write on this bank row recorded it. None when the match changed no payee,
    the row no longer carries the entry's, or a person or an agent chose it
    (the match gives none over such a choice, so it was made since)."""
    entry = session.get(Transaction, match.expected_id)
    if (
        entry is None
        or head.payee_id != entry.payee_id
        or hand_entries.payee_chosen_by_person(session, head)
    ):
        return None
    # The match follows a pending to its posted row (``matching``), so an
    # earlier row than the match's is the pending: its payee was its own.
    for record in hand_entries.line_history(
        session, head, also=("transaction.split",), until=match.posted_id
    ):
        after = (record.before_after or {}).get("after") or {}
        if after.get("match_id") != str(match.id):
            continue
        if "previous_payee_id" not in after:
            return None
        previous_id = after["previous_payee_id"]
        previous = session.get(Payee, uuid.UUID(previous_id)) if previous_id else None
        return previous.name if previous is not None else ""
    return None


def _give_back_payee(
    session: Session,
    *,
    head: Transaction,
    match: "Match",
    actor_token_id: uuid.UUID | None,
    payee: str,
) -> Transaction | None:
    """``undo`` for a row that keeps its category or lines: only its payee
    goes back, a pending row's in place, a posted one's by reversal and
    replacement of the same origin. Audited ``transaction.restore_payee``,
    which says nothing of how the category was chosen, so that reads as it
    did. None when an account of the row is closed."""
    from purser import audit, historical_edits, splits
    from purser import ledger as ledger_service
    from purser.core import ledger as core

    if any(p.account.closed_at is not None for p in head.postings if not p.account.is_virtual):
        return None
    reason = {
        "match_id": str(match.id),
        "reason": "the match that gave this payee was undone",
    }
    ledger_service.lock_rows(session, [head])
    if head.status == "posted":
        # The bank rows a transfer or a split carries follow the correction.
        children = historical_edits._children(session, head)
        row = ledger_service.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=session.get(ApiToken, actor_token_id) if actor_token_id is not None else None,
            replacement_specs=ledger_service._specs_of(head),
            split_account_id=head.split_account_id,
            origin=core.Origin(head.origin),
            payee_name=payee,
            action="transaction.restore_payee",
            audit_extra={**reason, "payee": payee or None},
        )
        row.entered_on = head.entered_on
        splits.carry_folded(session, children, row)
        return row
    before = {"payee": head.payee.name if head.payee else None}
    head.payee = ledger_service.resolve_payee(session, payee) if payee else None
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transaction.restore_payee",
        entity_type="transaction",
        entity_id=head.id,
        before=before,
        after={"payee": payee or None, **reason},
    )
    return head


def _give_back_category(
    session: Session,
    *,
    head: Transaction,
    match: "Match",
    actor_token_id: uuid.UUID | None,
    payee: str | None,
) -> Transaction | None:
    """``undo`` for a flat row: back to the category it had before the match
    gave it the entry's (decision 189), as the entry's categorization recorded
    it (``previous_category_id``, so a rename or a move since does not lose
    it), and to ``payee`` when the match's payee goes back too. A pending row
    in place, a posted one by reversal and replacement of origin ``rule``
    (automation's), audited ``transaction.categorize`` by whoever undid the
    match with the source automation had recorded (``previous_source``, else
    ``hand_entries.SOURCE_MATCH_UNDONE``), ``restored: true`` and the
    ``match_id``. A category that was already the entry's
    (``provenance_only``) changes nothing in the ledger: the audit row alone
    records it as automation's again.

    None when the row's category is not the entry's: a person or an agent
    chose it, before the match or since, or on the pending the row posted
    from. None too when the categorization recorded no earlier category (one
    written before decision 189)."""
    from purser import audit
    from purser import ledger as ledger_service
    from purser.core import ledger as core

    _kind, decided = hand_entries._category_choice(session, head)
    given = ((decided.before_after if decided else None) or {}).get("after") or {}
    if (
        given.get("match_id") != str(match.id)
        or given.get("source") not in hand_entries.ENTRY_SOURCES
        or "previous_category_id" not in given
    ):
        return None
    legs = hand_entries.flat_category(head)
    if legs is None:
        return None
    real, current = legs
    # By id: a category renamed or moved since the settle is still the one.
    previous = session.get(Account, uuid.UUID(given["previous_category_id"]))
    if previous is None or real.account.closed_at is not None:
        return None
    provenance: dict[str, Any] = {
        "source": given.get("previous_source") or hand_entries.SOURCE_MATCH_UNDONE,
        "restored": True,
        "match_id": str(match.id),
        "reason": "the match that gave this category was undone",
    }
    if payee is None and (given.get("provenance_only") or current.account_id == previous.id):
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=head.id,
            before={"category": str(current.account.path)},
            after={"category": str(previous.path), "provenance_only": True, **provenance},
        )
        return None
    ledger_service.lock_rows(session, [head])
    if head.status == "posted":
        specs = core.expand_flat(
            account_id=real.account_id,
            category_id=previous.id,
            amount=core.quantize(Decimal(real.amount)),
            currency=real.currency.strip(),
        )
        return ledger_service.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=session.get(ApiToken, actor_token_id) if actor_token_id is not None else None,
            replacement_specs=specs,
            origin=core.Origin.RULE,
            payee_name=payee,
            action="transaction.categorize",
            audit_extra={**provenance, "category": str(previous.path)},
        )
    before = {"category": str(current.account.path)}
    current.account = previous  # relationship, not FK (expire_on_commit=False)
    if payee is not None:
        head.payee = ledger_service.resolve_payee(session, payee) if payee else None
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=head.id,
        before=before,
        after={"category": str(previous.path), **provenance},
    )
    return head
