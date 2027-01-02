"""Transaction edits: in-place updates, reversal + replacement corrections,
machine recategorization and the status funnel (DESIGN §4)."""

import uuid
from collections.abc import Iterable
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import (
    audit,
    balances,
    clock,
    due_entries,
    events,
    hand_entries,
    transaction_identity,
    voids,
)
from purser.admin import security
from purser.core import ledger as core
from purser.ledger.accounts import (
    ASSET_ENTRY_PATHS,
    OPENING_PATH,
    SECURITIES_PATH,
    _assert_accounts_open,
    has_clearing_leg,
    held_by_trade,
    historical_accounts,
    is_system_account,
    lock_transaction,
    refuse_system_account,
    require_securities_trade_account,
    resolve_account,
    securities_account,
)
from purser.ledger.errors import LedgerError, RowBusy, RowChanged
from purser.ledger.payees import resolve_payee
from purser.ledger.tx_create import (
    _actor_origin,
    _persist_transaction,
    _tx_audit_shape,
    check_category_currency,
)
from purser.ledger.tx_read import get_transaction
from purser.models import Account, ApiToken, Match, Posting, Schedule, Transaction

# ---------------------------------------------------------------------------
# Transactions — update / lifecycle
# ---------------------------------------------------------------------------


def update_transaction(
    session: Session,
    *,
    tx_id: uuid.UUID,
    token: ApiToken,
    date: date_type | None = None,
    amount: Decimal | None = None,
    category_ref: str | None = None,
    payee_name: str | None = None,
    description: str | None = None,
    account_ref: str | None = None,
    securities_trade: bool | None = None,
    enter_due: bool = True,
    refresh_schedule: bool = True,
    addressed_as: uuid.UUID | None = None,
    via_suggestion: uuid.UUID | None = None,
    change_note: str | None = None,
) -> Transaction:
    """Edit semantics by status (DESIGN §4):

    - expected/pending: freely editable in place; on a transfer ``amount``
      is the leg of the side ``account_ref`` names (a schedule instance
      defaults to its schedule account) and both legs move, direction fixed
      (``transfers.set_amount_in_place``, decision 78)
    - posted: atomic reversal + replacement pair linked via reverses_id;
      requires write scope (immutability is not proposable-around); a
      posted transfer takes a payee or a description here, and its amount
      or date through the reviewed edit (``historical_edits``: both legs
      corrected together, decision 230), or an unlink when it carries bank
      rows; ``transfers.posted_edit_refusal`` names the step
    - the category a pending or posted row already has, named alone, is
      recorded as the person's choice and the row stays as it is
      (``hand_entries.confirm_choices``)
    - a schedule instance is pinned by an amount, date or category edit;
      description and payee are labels and leave it unpinned (decision 79)
    - ``payee_name`` None leaves the payee, "" takes it off

    Category carries the transfer sugar (DESIGN §3.3): '[account]' converts
    the row to a transfer to that account; a plain category on a
    transfer-shaped row converts it back (``account_ref`` names which side
    keeps the row). Conversions are their own operation — no other field
    may change in the same call.

    ``securities_trade=True`` marks a flat row on a feed-holdings brokerage
    account as a securities trade (#591, decision 119): its category leg is
    re-pointed to ``equity.securities`` by the ordinary category edit (in
    place, or the correction pair on a posted row). Nothing else may name
    that account as a category. A marked row is changed back by naming any
    category; ``securities_trade=False`` needs that category. A row a
    recorded trade holds (decision 103) stays read-only.
    """
    if date is not None and (problem := core.date_range_problem(date)) is not None:
        # A row moved outside the ledger's dates (the day before an account's
        # earliest row would not exist, and no such date is plausible).
        raise LedgerError(problem)
    if securities_trade is True and category_ref is not None:
        raise LedgerError(
            "securities_trade=true replaces the category: send one or the other, not both"
        )
    if securities_trade is False and category_ref is None:
        raise LedgerError(
            "to change a securities trade back, name the category it should have (category)"
        )
    tx = get_transaction(session, tx_id)
    accounts = {p.account_id for p in tx.postings} if tx.status == "posted" else set()
    if tx.status == "posted" and category_ref and (ref := core.parse_transfer_target(category_ref)):
        accounts.add(resolve_account(session, ref).id)
    with historical_accounts(session, accounts):
        return _edit_transaction(
            session,
            tx=tx,
            token=token,
            date=date,
            amount=amount,
            category_ref=category_ref,
            payee_name=payee_name,
            description=description,
            account_ref=account_ref,
            securities_trade=securities_trade,
            addressed_as=addressed_as,
            enter_due=enter_due,
            refresh_schedule=refresh_schedule,
            via_suggestion=via_suggestion,
            change_note=change_note,
        )


def _edit_transaction(
    session: Session,
    *,
    tx: Transaction,
    token: ApiToken,
    date: date_type | None,
    amount: Decimal | None,
    category_ref: str | None,
    payee_name: str | None,
    description: str | None,
    account_ref: str | None,
    securities_trade: bool | None,
    addressed_as: uuid.UUID | None,
    enter_due: bool,
    refresh_schedule: bool,
    via_suggestion: uuid.UUID | None,
    change_note: str | None,
) -> Transaction:
    from purser import historical_edits, matching, transfers

    tx_id = tx.id
    target_ref = core.parse_transfer_target(category_ref) if category_ref else None
    if target_ref:
        target = resolve_account(session, target_ref)
        transfers.lock_transfer_accounts(session, [tx], also=[target.id])
    elif tx.entry_terms is not None and transfers.is_transfer_shaped(tx):
        transfers.lock_transfer_accounts(session, [tx])
    due_schedule = None
    if tx.schedule_id is not None and tx.status == "expected":
        if date is not None:
            due_entries.lock_entry_accounts(session, tx)
        due_schedule = due_entries.lock_schedule(session, tx.schedule_id)
        tx = lock_transaction(session, tx_id)
    if tx.status == "posted" and tx.schedule_id is not None and date is not None:
        timing_owner = session.get(Schedule, tx.schedule_id)
        if timing_owner is not None and timing_owner.timing_varies:
            due_entries.lock_schedule(session, tx.schedule_id)
    # Locked before its checks: a concurrent merge or correction of this row
    # waits for this edit, or this edit for it (#386 review).
    lock_rows(session, [tx])
    if addressed_as is not None:
        transaction_identity.confirm_target(session, addressed_as, tx_id)
    if tx.status == core.Status.VOID:
        raise LedgerError("void transactions are immutable lineage")
    # Only a scoped historical correction can post on a closed account.
    _assert_accounts_open(session, {p.account_id for p in tx.postings})
    if tx.status == core.Status.POSTED:
        # A posted row is corrected at most once; the correction chain
        # continues from the replacement. Checked before the transfer sugar
        # too (#386 review): converting a corrected original would merge or
        # absorb it while its replacement stays live. Backstopped by
        # transactions_reverses_id_uniq.
        refuse_corrected(session, tx)
    if tx.status == "posted" and not security.can_write(token.scopes):
        raise LedgerError("editing a posted transaction requires write scope")
    if tx.status == "posted" and not securities_trade:
        fields = historical_edits.HistoricalEditIn.model_construct(
            date=date,
            amount=amount,
            account=account_ref,
            category=category_ref,
            payee=payee_name,
        )
        complex_row = (
            transfers.is_transfer(tx) or tx.split_account_id or has_clearing_leg(tx.postings)
        )
        # Repointing a transfer through PATCH already validates linkage in
        # convert_to_transfer, and cannot change it without a register side.
        repoint = (
            transfers.is_transfer(tx)
            and category_ref
            and core.parse_transfer_target(category_ref)
            and not account_ref
        )
        if (
            not repoint
            and (date is not None or amount is not None or category_ref is not None)
            and (complex_row or matching.holds_a_match(session, tx))
        ):
            # The public PATCH has no explicit match-removal consent.
            impact = historical_edits._inspect(session, tx.id, fields)
            if impact.remove:
                raise LedgerError(
                    "this edit would unlink a transfer or undo a match; "
                    f"preview it with POST /transactions/{tx.stable_id}/edit-preview, then confirm "
                    "with edit-apply"
                )
        if (
            complex_row
            and category_ref is None
            and amount is None
            and date is None
            and (payee_name is not None or description is not None)
        ):
            return historical_edits._correct(
                session,
                tx,
                token,
                _specs_of(tx),
                tx.split_account_id,
                fields,
                description=description,
            )
    if tx.split_account_id is None and has_clearing_leg(tx.postings):
        # A merge's record row keeps the bank's amount, date and text, and
        # its category is the merge (#1042 A8): unmerge to change it.
        from purser import merges

        merges.refuse(session, tx, "changing it")

    if securities_trade:
        if tx.status == core.Status.EXPECTED.value:
            raise LedgerError(
                "an expected row is a forecast, not a trade: mark the pending or posted row "
                "the broker recorded (schedules never book to the securities account)"
            )
        if tx.split_account_id is not None:
            raise LedgerError(
                "a split row cannot be a securities trade: remove the split first "
                "(unsplit_transaction, DELETE /transactions/{id}/split)"
            )
        if transfers.is_transfer(tx):
            raise LedgerError(
                "a transfer is not a securities trade: a trade's cash has one real leg, on the "
                "brokerage account. Convert the transfer back to a category first"
            )
        real_legs = [p for p in tx.postings if not p.account.is_virtual]
        if len(real_legs) == 1:
            require_securities_trade_account(real_legs[0].account)
        category_ref = str(securities_account(session).id)
    if category_ref is not None:
        other_edits = (date, amount, payee_name, description)
        target_ref = core.parse_transfer_target(category_ref)
        if target_ref is not None:
            if any(v is not None for v in other_edits):
                raise LedgerError("convert to a transfer separately from other edits")
            return transfers.convert_to_transfer(session, tx=tx, target_ref=target_ref, token=token)
        if transfers.is_transfer(tx):
            if any(v is not None for v in other_edits):
                raise LedgerError("recategorize a transfer separately from other edits")
            converted = transfers.convert_to_category(
                session,
                tx=tx,
                category_ref=category_ref,
                keep_account_ref=account_ref,
                token=token,
            )
            hand_entries.keep_choice(session, converted, resolve_account(session, category_ref))
            return converted
    if tx.status == core.Status.POSTED:
        if not security.can_write(token.scopes):
            raise LedgerError("editing a posted transaction requires write scope")
        if transfers.is_transfer(tx):
            raise LedgerError(transfers.posted_edit_refusal(session, tx))
    if (
        category_ref is not None
        and not securities_trade
        and tx.status in (core.Status.POSTED, core.Status.PENDING)
        and all(v is None for v in (date, amount, payee_name, description))
    ):
        real, category = _flat_legs(tx, marked_editable=_marked_editable(session, tx))
        named = resolve_account(session, category_ref)
        if named.id == category.account_id:
            _check_new_category(real, named, securities_trade=False)
            hand_entries.confirm_choices(session, [tx], token=token, suggestion_id=via_suggestion)
            return tx
    if tx.status == core.Status.POSTED:
        return _reverse_and_replace(
            session,
            tx=tx,
            token=token,
            date=date,
            amount=amount,
            category_ref=category_ref,
            payee_name=payee_name,
            description=description,
            securities_trade=bool(securities_trade),
            via_suggestion=via_suggestion,
        )

    from purser import occurrences, schedule_timing

    planned_payment = tx.superseded_by is None and (
        tx.status == core.Status.EXPECTED
        or (tx.status == core.Status.PENDING and tx.schedule_id is not None)
    )
    certainty_row = None
    if due_entries.is_plan(tx) and (amount is not None or date is not None):
        certainty_row = occurrences.remember(session, tx, reason="edit", actor=token.id)
    entered_row = None
    if amount is not None and occurrences.awaits_bank(tx):
        # An entered occurrence is marked as an estimate until someone sets its
        # amount (decision 504).
        owner = session.get(Schedule, tx.schedule_id)
        if owner is not None and any(p.account_id == owner.account_id for p in tx.postings):
            entered_row = occurrences.remember(session, tx, reason="edit", actor=token.id)
    before = _tx_audit_shape(tx, _specs_of(tx))
    old_date = tx.date
    was_pending = tx.status == core.Status.PENDING
    # Postings first: they validate before anything on the row changes.
    if amount is not None or category_ref is not None:
        if transfers.is_transfer(tx):
            # A category on a transfer returned above, so this is an amount.
            assert amount is not None
            transfers.set_amount_in_place(session, tx=tx, amount=amount, account_ref=account_ref)
        else:
            real, category = _flat_legs(tx, marked_editable=_marked_editable(session, tx))
            new_amount = core.quantize(amount if amount is not None else real.amount)
            if new_amount == 0:
                raise LedgerError("amount must be nonzero")
            new_category = (
                resolve_account(session, category_ref) if category_ref else category.account
            )
            if not new_category.is_virtual:
                raise LedgerError(f"{new_category.path} is not a category")
            if category_ref:
                _check_new_category(real, new_category, securities_trade=bool(securities_trade))
            real.amount = new_amount
            category.amount = -new_amount
            # The relationship, not the FK: the session keeps loaded objects
            # (expire_on_commit=False), so the response would otherwise read
            # the old category (#383).
            category.account = new_category
    if date is not None:
        tx.date = date
        tx.status = due_entries.dated_status_of(session, tx, core.Status(tx.status), date).value
    if description is not None:
        tx.description = description
    if payee_name is not None:
        tx.payee = resolve_payee(session, payee_name) if payee_name else None
    evidence_row = certainty_row or entered_row
    if evidence_row is not None:
        evidence = occurrences.Evidence(
            state="estimated",
            source="user" if token.kind == "session" else "agent",
            as_of=clock.ledger_today(),
            note=schedule_timing.DATE_OVERRIDE_NOTE,
        )
        if amount is not None:
            schedule = session.get(Schedule, tx.schedule_id)
            assert schedule is not None
            occurrences.set_evidence(
                evidence_row, "amount", evidence, occurrences.amount_of(tx, schedule), token
            )
        if date is not None and certainty_row is not None:
            occurrences.set_evidence(certainty_row, "date", evidence, tx.date, token)
    session.flush()
    # In-place edits move date/amount on countable rows; expected rows are
    # outside the balance set. min() covers a date moved in either direction.
    if was_pending or tx.status == core.Status.PENDING.value:
        balances.mark_dirty(session, min(old_date, tx.date))
    from purser import schedules as schedules_service

    # A token-bearing amount/date/category edit of a schedule instance is the
    # user's override: pin it so the rule's refresh/resync never undoes it
    # (#231). Description and payee are labels, not overrides: they leave the
    # instance on the rule's estimate (decision 79).
    date_selected = date is not None and certainty_row is not None
    varying = due_schedule is not None and due_schedule.timing_varies
    if varying and date_selected and certainty_row is not None:
        tx.schedule_pinned_at = certainty_row.date_set_at
    if refresh_schedule:
        override = date is not None or amount is not None or category_ref is not None
        schedules_service.touch_instance(
            session, tx, pin=override and (not varying or tx.schedule_pinned_at is None)
        )
    after = _tx_audit_shape(tx, _specs_of(tx))
    if planned_payment and (
        change_note is not None or tx.date != old_date or after["postings"] != before["postings"]
    ):
        before["change_note"] = tx.change_note
        tx.change_note = (change_note or "").strip() or None
        after["change_note"] = tx.change_note
    if payee_name is not None:
        after["payee_selected"] = True
    # A person can confirm what a rule or payee memory already picked:
    # identical postings alone cannot distinguish that from a label edit.
    if tx.status == core.Status.PENDING and category_ref and not securities_trade:
        from purser.categorize import UNCATEGORIZED_PATHS

        hand_entries.keep_choice(session, tx, new_category)
        if new_category.path not in UNCATEGORIZED_PATHS:
            after["source"] = hand_entries.SOURCE_PERSON
    audit.record(
        session,
        actor_token_id=token.id,
        action="transaction.update",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after=after,
    )
    if enter_due and date is not None and due_schedule is not None:
        due_entries.enter_edited_occurrence(session, tx, due_schedule, token)
    return tx


def _specs_of(tx: Transaction) -> list[core.PostingSpec]:
    return [
        core.PostingSpec(
            account_id=p.account_id,
            amount=Decimal(p.amount),
            currency=p.currency.strip(),
            memo=p.memo,
            takes_difference=p.takes_difference,
            tags=tuple(link.tag_id for link in p.tag_links) if tx.split_account_id else (),
        )
        for p in tx.postings
    ]


def _marked_editable(session: Session, tx: Transaction) -> bool:
    """A row on equity.securities that no recorded trade holds: marked a
    securities trade by a person, an agent or a rule, or a balance true-up
    (decision 119). Only such a row's securities leg may be edited."""
    return any(
        p.account.is_virtual and p.account.path == SECURITIES_PATH for p in tx.postings
    ) and not held_by_trade(session, tx)


def _check_new_category(real: Posting, category: Account, *, securities_trade: bool) -> None:
    """A category a person or an agent chose: never a system account, except
    equity.securities through ``securities_trade`` on a feed-holdings
    brokerage row (decision 119)."""
    if securities_trade and category.path == SECURITIES_PATH:
        require_securities_trade_account(real.account)
    else:
        refuse_system_account(category)
    check_category_currency(real.currency, category)


def _flat_legs(tx: Transaction, *, marked_editable: bool = False) -> tuple[Posting, Posting]:
    """(real leg, category leg) of a flat transaction; any other shape is
    refused. ``update_transaction`` sends transfers to ``transfers`` first,
    so the message names what a flat edit needs rather than a transfer. A
    split row (it carries the split marker, decision 118) is edited only
    through the split path, and the refusal says so. ``marked_editable``: the
    row's equity.securities leg is a mark no trade holds (``_marked_editable``),
    which the person's own edit may change (decision 119)."""
    real = [p for p in tx.postings if not p.account.is_virtual]
    virtual = [p for p in tx.postings if p.account.is_virtual]
    if tx.split_account_id is not None:
        raise LedgerError(
            f"this row is a split ({len(tx.postings) - 1} lines): change its lines with "
            "split_transaction (PUT /transactions/{id}/split), or remove the split with "
            "unsplit_transaction (DELETE /transactions/{id}/split)"
        )
    if len(tx.postings) != 2 or len(real) != 1 or len(virtual) != 1:
        raise LedgerError(
            "only a row with one real leg and one category leg can be edited this way"
        )
    if is_system_account(virtual[0].account) and virtual[0].account.path in ASSET_ENTRY_PATHS:
        # A change in an asset's value (decision 113) is corrected by its own
        # reversal, so it stays against equity.revaluation.
        raise LedgerError(
            "this row is a change in an asset's value; reverse it (reverse_value_change, "
            "or POST /value-changes/{transaction_id}/reverse) and record the right figure"
        )
    if (
        is_system_account(virtual[0].account)
        and virtual[0].account.path == OPENING_PATH
        and tx.origin == core.Origin.IMPORT
    ):
        # An opening balance a file import booked (issue #860): the file's
        # statement of what the account held, neither income nor spending.
        raise LedgerError(
            "this row is the opening balance a file import recorded, against the system "
            f"account {OPENING_PATH}; reconcile the account to a statement "
            "(reconcile_account) to correct its balance"
        )
    if is_system_account(virtual[0].account) and virtual[0].account.path == OPENING_PATH:
        # An account's starting balance (decision 123) is derived from the
        # bank's balance and kept in step by Purser, so it is not edited.
        raise LedgerError(
            "this row is the account's starting balance, which Purser derives from the "
            "bank's balance; reconcile the account to a statement (reconcile_account) to "
            "correct its balance, or remove the starting balance (set_starting_balance "
            "with remove, or DELETE /accounts/{id}/starting-balance)"
        )
    if marked_editable and virtual[0].account.path == SECURITIES_PATH:
        return real[0], virtual[0]
    if is_system_account(virtual[0].account):
        # The cash of a securities trade (decision 103) moves with its trade:
        # an edit here would part the cash leg from the share leg.
        raise LedgerError(
            f"this row is the cash of a securities trade ({virtual[0].account.path}); it "
            "moves with its trade, so reverse the trade's position event instead"
        )
    return real[0], virtual[0]


def refuse_corrected(session: Session, tx: Transaction, *, restoring: bool = False) -> None:
    """Refuse a row a correction already replaced: it stays posted while its
    replacement carries it on, so the correction chain continues from the
    replacement — and merging, absorbing or converting the original would
    leave the replacement live beside the result, counting the money twice
    (#386 review). THE corrected-row check of every write path.

    It also refuses the zero head of a live void (decision 174): an edit,
    split, merge, match or link of it would leave the void naming a row that
    no longer stands. Only the restore itself (``restoring``) corrects it."""
    corrected = session.execute(
        select(Transaction.id).where(Transaction.reverses_id == tx.id).limit(1)
    ).first()
    if corrected is not None:
        raise RowChanged("transaction already corrected; edit the replacement instead")
    if not restoring:
        refusal = voids.voided_refusal(session, tx)
        if refusal is not None:
            raise RowChanged(refusal)


def lock_rows(session: Session, txs: Iterable[Transaction], *, skip_locked: bool = False) -> None:
    """Lock the rows a merge, an absorb, a conversion or a correction is
    about to change (``SELECT … FOR NO KEY UPDATE``, in id order) and reload
    them, so the caller's checks — still live, never corrected — read what
    is committed now: a merge and a concurrent correction of one bank row
    serialize instead of both landing (#386 review). Taken before anything
    the write marks dirty: rows first, the balance watermark after.

    ``skip_locked`` is for a writer that may already hold the watermark (an
    automatic pass after its first write): it never waits, and raises
    ``RowBusy`` when another writer holds one of the rows (#824 round 5)."""
    ids = sorted({tx.id for tx in txs})
    if not ids:
        return
    locked = session.execute(
        select(Transaction)
        .where(Transaction.id.in_(ids))
        .order_by(Transaction.id)
        .with_for_update(key_share=True, skip_locked=skip_locked)  # FOR NO KEY UPDATE
        .execution_options(populate_existing=True)
    ).all()
    if len(locked) < len(ids):
        if skip_locked:
            raise RowBusy("a transaction is held by another writer")
        # Removed while this write waited (an operator's purge holds the
        # ledger until it commits, #922): never write against a row that is
        # not there.
        gone = sorted(set(ids) - {tx.id for (tx,) in locked})
        raise RowChanged(f"transaction {gone[0]} no longer exists")


def _reverse_and_replace(
    session: Session,
    *,
    tx: Transaction,
    token: ApiToken,
    date: date_type | None,
    amount: Decimal | None,
    category_ref: str | None,
    payee_name: str | None,
    description: str | None,
    securities_trade: bool = False,
    via_suggestion: uuid.UUID | None = None,
) -> Transaction:
    # Validate the replacement BEFORE persisting anything: a failure here must
    # not leave a dangling reversal behind.
    real, category = _flat_legs(tx, marked_editable=_marked_editable(session, tx))
    new_amount = core.quantize(amount if amount is not None else real.amount)
    if new_amount == 0:
        raise LedgerError("amount must be nonzero")
    new_category = resolve_account(session, category_ref) if category_ref else category.account
    if not new_category.is_virtual:
        raise LedgerError(f"{new_category.path} is not a category")
    if category_ref:
        _check_new_category(real, new_category, securities_trade=securities_trade)

    replacement_specs = core.expand_flat(
        account_id=real.account_id,
        category_id=new_category.id,
        amount=new_amount,
        currency=real.currency.strip(),
    )
    if category_ref and not securities_trade:
        hand_entries.keep_choice(session, tx, new_category)
    return reverse_and_replace_with_specs(
        session,
        tx=tx,
        token=token,
        replacement_specs=replacement_specs,
        date=date,
        payee_name=payee_name,
        description=description,
        # A person can name the category a rule or the AI already picked:
        # identical postings alone cannot tell that from a label edit.
        audit_extra={
            "category_selected": bool(category_ref),
            **({"suggestion_id": str(via_suggestion)} if via_suggestion else {}),
        },
    )


def reverse_and_replace_with_specs(
    session: Session,
    *,
    tx: Transaction,
    token: ApiToken | None,
    replacement_specs: list[core.PostingSpec],
    date: date_type | None = None,
    payee_name: str | None = None,
    description: str | None = None,
    origin: core.Origin | None = None,
    action: str = "transaction.correct",
    audit_extra: dict[str, Any] | None = None,
    split_account_id: uuid.UUID | None = None,
    split_line_date: date_type | None = None,
    restoring: bool = False,
    restore_labels: Transaction | None = None,
) -> Transaction:
    """The correction pair for a posted row, with the replacement's postings
    supplied by the caller — shared by flat recategorization, transfer
    conversion, machine categorization and splits. ``token=None`` is a system
    actor (scope gates are the caller's responsibility).

    ``split_account_id`` is the replacement's split marker (decision 118):
    set when the replacement is a split, None for every other shape. The
    reversal always carries the original's marker, so the reversal of a
    split is classified as what it negates — never as a transfer.

    ``restoring`` is ``voids.restore``'s alone: the one correction allowed on
    a void's zero head (decision 174)."""
    # The row is locked and reloaded first, so a merge or another correction
    # that committed meanwhile is seen: a correction of a row voided into a
    # transfer, or corrected twice, would leave two live copies (#386 review).
    lock_rows(session, [tx])
    if tx.status != core.Status.POSTED:
        raise RowChanged(f"transaction {tx.id} is {tx.status}, not posted")
    refuse_corrected(session, tx, restoring=restoring)
    original_specs = _specs_of(tx)
    reversal = _persist_transaction(
        session,
        specs=core.reversal_postings(original_specs),
        date=tx.date,
        payee_name=None,
        description=f"Reversal of {tx.stable_id}",
        requested_status=core.Status.POSTED,
        origin=core.Origin.SYSTEM,
        token=token,
        reverses_id=tx.id,
        stable_id=tx.stable_id,
        correction={"part": "reversal", "corrects": str(tx.id)},
        split_account_id=tx.split_account_id,
    )
    payee = tx.payee.name if tx.payee else None
    replacement = _persist_transaction(
        session,
        specs=replacement_specs,
        date=date or tx.date,
        payee_name=(restore_labels.payee.name if restore_labels.payee else None)
        if restore_labels is not None
        else payee
        if payee_name is None
        else payee_name,
        description=restore_labels.description
        if restore_labels is not None
        else description
        if description is not None
        else tx.description,
        requested_status=core.Status.POSTED,
        origin=origin if origin is not None else _actor_origin(token),
        token=token,
        reverses_id=reversal.id,
        stable_id=tx.stable_id,
        correction={"part": "replacement", "corrects": str(tx.id)},
        entry_terms=tx.entry_terms,
        change_note=tx.change_note,
        # The corrected row is still the occurrence it was: without its
        # schedule it reads as a manual transaction everywhere (#1604), and
        # an occurrence a person edited stays marked as edited (#1664).
        schedule_id=tx.schedule_id,
        occurrence_date=tx.occurrence_date,
        schedule_pinned_at=tx.schedule_pinned_at,
        split_account_id=split_account_id,
        split_line_date=(split_line_date or tx.split_line_date)
        if split_account_id is not None
        else None,
    )
    # The funnel marked the pair's (possibly NEW) date; a date moved FORWARD
    # still demotes the original at its OLD date, so cover that too.
    balances.mark_dirty(session, tx.date)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="transaction",
        entity_id=tx.id,
        before=_tx_audit_shape(tx, original_specs),
        after={
            "reversal_id": str(reversal.id),
            "replacement_id": str(replacement.id),
            **_tx_audit_shape(replacement, replacement_specs),
            **(audit_extra or {}),
            **(
                {"payee_selected": True}
                if action == "transaction.correct" and token is not None and payee_name is not None
                else {}
            ),
        },
    )
    if replacement.schedule_id is not None and replacement.date != tx.date:
        from purser import schedules as schedules_service

        schedules_service.reflow_timing(session, replacement, payment=True)
    return replacement


def recategorize_posted(
    session: Session,
    *,
    tx: Transaction,
    category_id: uuid.UUID,
    token: ApiToken | None,
    provenance: dict[str, Any],
) -> Transaction:
    """Machine categorization of a POSTED row: the standard reversal +
    replacement pair, replacement ``origin=rule`` (it exists for exactly
    this), provenance recorded in the audit row. ``token=None`` is the
    scheduled system pass; the caller enforces scope for token-bearing runs.
    """
    lock_rows(session, [tx])
    refuse_corrected(session, tx)
    real, _category = _flat_legs(tx)
    category = session.get(Account, category_id)
    if category is None:
        raise LedgerError("category not found")
    check_category_currency(real.currency, category)
    specs = core.expand_flat(
        account_id=real.account_id,
        category_id=category_id,
        amount=core.quantize(Decimal(real.amount)),
        currency=real.currency.strip(),
    )
    return reverse_and_replace_with_specs(
        session,
        tx=tx,
        token=token,
        replacement_specs=specs,
        origin=core.Origin.RULE,
        action="transaction.categorize",
        audit_extra=provenance,
    )


def transition_status(
    session: Session,
    *,
    tx_id: uuid.UUID,
    new_status: core.Status,
    token: ApiToken | None,
    addressed_as: uuid.UUID | None = None,
) -> Transaction:
    """The status funnel (DESIGN §4). ``token=None`` is the system actor —
    the guarded retired-rows purge voids through here (#284) — and may never
    post: posting is a token-bearing decision about a row. Voiding a pending
    that a live match names releases or rescinds that match (decision 69).

    The row is locked before its status is read (#824 round 5): a pending's
    whole bank line first, as every match decision locks it, so a void waits
    for a confirm on the line and then sees its match; an expected row
    alone, so a concurrent match that voids it is seen and the transition is
    refused instead of overwriting the settlement (an expected marked posted
    over its match would count the money twice)."""
    from purser import matching  # function-local: matching imports this module

    tx = get_transaction(session, tx_id)
    schedule = None
    # Posting a planned occurrence whose schedule has lines enters it first,
    # so it is posted as the split entry writes (decision 308): its entry
    # accounts are taken before the schedule and the row.
    enters = (
        new_status == core.Status.POSTED
        and due_entries.is_plan(tx)
        and tx.schedule_id is not None
        and due_entries.has_lines(session, tx.schedule_id)
    )
    if enters:
        due_entries.lock_entry_accounts(session, tx)
    if due_entries.is_plan(tx) and tx.schedule_id is not None:
        schedule = due_entries.lock_schedule(session, tx.schedule_id)
    timing_receiver = None
    if tx.status == "pending" and new_status == core.Status.POSTED:
        timing_receiver = session.scalar(
            select(Transaction)
            .join(Match, Match.expected_id == Transaction.id)
            .join(Schedule, Schedule.id == Transaction.schedule_id)
            .where(
                Match.posted_id == tx.id,
                Match.state == "confirmed",
                Schedule.timing_varies.is_(True),
            )
        )
        if timing_receiver is not None and timing_receiver.schedule_id is not None:
            due_entries.lock_schedule(session, timing_receiver.schedule_id)
    if tx.status == core.Status.PENDING:
        matching.lock_bank_line(session, tx.id)
    tx = lock_transaction(session, tx_id)
    if addressed_as is not None:
        transaction_identity.confirm_target(session, addressed_as, tx.id)
    _assert_accounts_open(session, {p.account_id for p in tx.postings})
    old = core.Status(tx.status)
    if old == core.Status.POSTED and new_status == core.Status.VOID:
        # Bare voids erase a posted row's balance effect with no lineage.
        # Void-with-link happens inside corrections and transfer merges only.
        raise LedgerError(
            "posted transactions cannot be voided directly; "
            "correct via PATCH or link it as a transfer"
        )
    if not core.can_transition(old, new_status):
        raise LedgerError(f"cannot transition {old.value} -> {new_status.value}")
    if new_status == core.Status.VOID:
        from purser import splits, transfers  # function-local: splits imports this package

        splits.refuse_void_with_backing(session, tx)
        if transfers.is_transfer_shaped(tx) and transfers.has_linked_originals(session, tx.id):
            raise LedgerError("unlink the transfer before voiding it")
    if new_status == core.Status.POSTED:
        if token is None or not security.can_write(token.scopes):
            raise LedgerError("posting a transaction requires write scope")
        if tx.id in due_entries.waiting_for_bank(session, [tx]):
            raise LedgerError("this entry is waiting for its bank transaction; find and match that")
        if due_entries.stays_pending(session, tx):
            raise LedgerError(due_entries.STAYS_PENDING)
        if old == core.Status.EXPECTED:
            from purser import expected  # function-local: expected imports this package

            expected.refuse_bank_fed(tx)
            due_entries.refuse_proposed(session, tx)
            due_entries.refuse_unsized(tx)
        if (
            enters
            and schedule is not None
            and due_entries.enter_marked_paid(session, tx, schedule, token)
        ):
            old = core.Status(tx.status)
    # A posted chain head is what a schedule estimate learns from (decision
    # 69): posting a matched pending by hand moves it as the feed posting it
    # would, so bracket the change with the same probe (#330).
    probes = (
        matching.estimate_probes_on(session, tx)
        if old == core.Status.PENDING and new_status == core.Status.POSTED
        else []
    )
    # A void row settles nothing (decision 69): voiding a matched pending by
    # hand settles its match the way the feed voiding it does, with no
    # successor (#343). Captured before the change, like the feed's.
    voided_match = (
        matching.live_match_on(session, tx)
        if old == core.Status.PENDING and new_status == core.Status.VOID
        else None
    )
    pending_transfer = matching._pending_transfer(tx)
    tx.status = new_status.value
    session.flush()
    if tx.schedule_id is not None or timing_receiver is not None:
        # A skipped (voided) instance keeps its occurrence_date, so the slot
        # stays filled and the bill does not come back; the schedule's
        # next_due moves on (#231).
        from purser import schedules as schedules_service

        if tx.schedule_id is not None:
            schedules_service.touch_instance(
                session, tx, pin=False, payment=new_status == core.Status.POSTED
            )
        if timing_receiver is not None:
            schedules_service.reflow_timing(session, timing_receiver, payment=True)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=f"transaction.{new_status.value}",
        entity_type="transaction",
        entity_id=tx.id,
        before={"status": old.value},
        after={"status": new_status.value},
    )
    if voided_match is not None:
        matching.settle_voided_pending(
            session,
            voided_match,
            successor=None,
            actor_token_id=token.id if token else None,
            reason="pending_voided",
        )
    if new_status == core.Status.VOID and (
        old == core.Status.EXPECTED
        or (old == core.Status.PENDING and hand_entries.has_one_real_account(tx))
    ):
        matching.rescind_expected_proposals(
            session, tx.id, actor_token_id=token.id if token else None
        )
    elif pending_transfer and new_status in (core.Status.VOID, core.Status.POSTED):
        matching.rescind_expected_proposals(
            session,
            tx.id,
            actor_token_id=token.id if token else None,
            reason=f"expected_{new_status.value}",
            pending_transfer=True,
        )
    # Only membership changes move balances: pending<->posted are both
    # countable, expected/void are not (decision 38). Marked after the
    # settlement (#824 round 6): the watermark is the lock order's last
    # level, and the settlement waits for match rows, so taking it first
    # could deadlock with a decision on that match that needs it next.
    countable = {core.Status.PENDING, core.Status.POSTED}
    if (old in countable) != (new_status in countable):
        balances.mark_dirty(session, tx.date)
    if new_status == core.Status.POSTED:
        events.emit(
            session,
            type_="transaction.posted",
            entity_type="transaction",
            entity_id=tx.id,
            payload={"date": tx.date.isoformat(), "description": tx.description},
        )
    matching.emit_estimate_changes(session, probes)
    return tx
