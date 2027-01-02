"""Write tools: the agent acts with the user's authority (#436).

Tools here declare the ``write`` or ``admin`` scope; a write is attributed in the
audit log and reversible, and proposing instead is the caller's choice per
call. Registered on import.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date as date_type
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import memos, transaction_identity, transfer_alerts
from purser import tags as tag_service
from purser.admin import security
from purser.db import consistent_read
from purser.mcp import asking
from purser.mcp._registry import (
    BROWSER_ONLY,
    McpAuthError,
    Principal,
    _acts_as_admin,
    _amount,
    _bank_text_out,
    _principal,
    _run,
    _token_row,
    audited_tool,
)
from purser.models import Schedule, Suggestion
from purser.privacy import NOTHING, Emits


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def create_transaction(
    account: str,
    category: str,
    amount: str,
    date_: str,
    payee: str | None = None,
    status: str = "pending",
    memo: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Create a transaction in the flat form, with the requested status
    (pending = the bank has not posted it yet; posted is immutable after).
    On a loan or property with a bank feed, posted is recorded as pending,
    or expected if dated ahead.
    memo is the person's own note on the row (what the register shows under
    the payee, at most 500 characters). tags are names from list_tags; one
    no tag has is refused with the nearest. A row's description is bank text, the
    text a bank or an import gave it: reads return it, nothing writes it by
    hand. When the row may be one side of a transfer,
    transfer_candidates lists the rows it may pair with, nearest first;
    confirm_transfer links one."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser.core import ledger as core

        principal = _principal()
        chosen = tag_service.resolve(session, tags or [])
        tx = ledger_service.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=category,
            amount=Decimal(amount),
            date=date_type.fromisoformat(date_),
            payee_name=payee,
            requested_status=core.Status(status),
            token=(token := _token_row(session, principal)),
        )
        memos.set_memo(session, tx=tx, memo=memo, token_id=token.id)
        if chosen:
            tag_service.set_tags(session, tx=tx, tags=chosen, token_id=token.id)
        return {"id": str(tx.id), "status": tx.status, **_transfer_candidates(session, tx)}

    return await _run(op)


def _transfer_candidates(session: Session, tx: Any) -> dict[str, Any]:
    """``transfer_candidates`` for a create's or an edit's answer (decision
    242), only when there are any: the pair as confirm_transfer takes it, the
    other row's account and date. No payee, text or amount."""
    from purser import transfers

    found = transfers.save_candidates(session, tx)
    if not found:
        return {}
    return {
        "transfer_candidates": [
            {
                "outgoing_id": str(c.outgoing_id),
                "incoming_id": str(c.incoming_id),
                "account": c.account.path,
                "date": c.other.date.isoformat(),
                "days_apart": c.days_apart,
            }
            for c in found
        ]
    }


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def update_transaction(
    transaction_id: str,
    amount: str | None = None,
    category: str | None = None,
    payee: str | None = None,
    account: str | None = None,
    securities_trade: bool | None = None,
    memo: str | None = None,
) -> dict[str, Any]:
    """Edit a transaction; only the fields sent change. pending/expected edit in
    place; posted becomes an atomic reversal+replacement pair. Sending only the
    category the row already has confirms it as the person's choice and rewrites
    nothing. memo is the person's own note ("" clears it); the bank's
    description is not edited.

    Transfers ride the category field: category='[account path]' converts the
    row into a transfer to that account (joining the bank transaction on the
    other side when one exists). To turn a transfer back into a categorized row,
    send a plain category plus account='the side that keeps the row'. A
    conversion must be the only change in the call.

    On a schedule's payment an amount or category edit pins it: the rule stops
    re-estimating it (reset_instance undoes that). An amount on an
    expected/pending transfer moves both legs and keeps the sign of account's
    leg; a posted or bank-linked one is refused.

    securities_trade=true (in place of category) marks a row on a bank-fed
    brokerage account as a buy or sell, never spending or income. Many rows at
    once: categorize_transactions. Lines of a split: split_transaction. A row
    that should not count: void_transaction.

    Details:

    A memo alone is an annotation and writes no correction (set_memo does the
    same). The description is the bank's or the import's words for the row.

    account on a transfer's amount defaults, for a schedule instance, to its
    schedule's account; the error on a posted or bank-linked transfer says how
    to correct it. A payee edit on a schedule instance is a label and does not
    pin it.

    A securities trade is a row such as "YOU BOUGHT", "Buy" or "Reinvestment" on
    an account whose holdings come from the feed; the shares are already in the
    feed's holdings. Purser never guesses which rows are trades. The result's
    suggestion_id is the rule the mark proposes in the inbox (rows like this
    one, on this account). To change a marked row back, send the category it
    should have. Refused on other accounts, transfers, splits, expected rows,
    and the cash of a trade recorded with record_sale (reverse that trade
    instead).

    As with create_transaction, transfer_candidates lists the rows the edited
    row may pair with as a transfer."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser import suggestions as suggestions_service

        principal = _principal()
        token = _token_row(session, principal)
        supplied = uuid.UUID(transaction_id)
        edits = (amount, category, payee, account, securities_trade)
        if memo is not None and all(value is None for value in edits):
            tx = ledger_service.get_transaction(
                session, transaction_identity.resolve(session, supplied)
            )
        else:
            tx = transaction_identity.write(
                session,
                supplied,
                lambda exact: ledger_service.update_transaction(
                    session,
                    tx_id=exact,
                    token=token,
                    amount=Decimal(amount) if amount else None,
                    category_ref=category,
                    payee_name=payee,
                    account_ref=account,
                    securities_trade=securities_trade,
                    addressed_as=supplied,
                ),
            )
        if memo is not None:
            memos.set_memo(session, tx=tx, memo=memo, token_id=token.id)
        out: dict[str, Any] = {
            "id": str(tx.id),
            "status": tx.status,
            **_transfer_candidates(session, tx),
        }
        if securities_trade:
            proposed = suggestions_service.propose_trade_rule(session, tx=tx, token=token)
            out["securities_trade"] = True
            out["suggestion_id"] = str(proposed.id) if proposed is not None else None
        return out

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=Emits(description=("memo",)))
async def set_memo(transaction_id: str, memo: str | None = None) -> dict[str, Any]:
    """Set, change or remove (memo omitted or "") the memo of a live row:
    the person's own note, which the register shows under the payee (at most
    500 characters). Any status, either side of a transfer, a split. An
    annotation: on a posted row it writes no correction, and it stays with
    the row through corrections and the bank's posted copy of a pending row.
    The row's description is bank text, the bank's or the import's words, and
    is not changed here."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service

        token = _token_row(session, _principal())
        exact = transaction_identity.resolve(session, uuid.UUID(transaction_id))
        row = ledger_service.get_transaction(session, exact)
        changed = memos.set_memo(session, tx=row, memo=memo, token_id=token.id)
        return {
            "id": str(row.stable_id),
            "memo": memos.own(session, row.stable_id),
            "changed": changed,
        }

    return await _run(op)


@audited_tool(
    kind="write",
    entity="transaction",
    scope="write",
    emits=Emits(amount=("transfer_clearing.sides[].amount",)),
)
async def mark_cleared(
    transaction_id: str,
    cleared: bool = True,
    account: str | None = None,
) -> dict[str, Any]:
    """Mark a transaction's side cleared, or take the mark away
    (cleared=false), when the bank's balance has it though no bank transaction does:
    a manual transaction, a transfer's side or a split's account line whose
    bank transaction has not come, a transaction rebuilt from a statement. The
    register shows a check dated the day it was marked. The mark changes what
    is cleared: the side leaves the transfer clearing label and is still
    eligible to match its bank transaction. A recorded waiting transfer side
    on an investment account can also be marked. On an account
    with no bank feed (checking, savings, cash, credit card) a transaction is
    not cleared until it is marked. account names
    the side; omitted, it is the side the register row shows across accounts
    (a split's own account, a transfer's outflow), so pass the account whose
    Not cleared lists the row. Any row it lists can be marked, except one the
    bank lists as pending, which clears when the bank posts it. A transfer
    still expected is entered (pending) first, and a row a file left
    uncleared is posted. Unmarking is always allowed;
    repeating a call changes nothing. reconcile_account marks the rows its
    statement covered, or the ones it is given."""

    def op(session: Session) -> dict[str, Any]:
        from purser import clearing, clock, transfer_clearing
        from purser import ledger as ledger_service

        token = _token_row(session, _principal())
        exact = transaction_identity.resolve(session, uuid.UUID(transaction_id))
        today = clock.ledger_today()
        account_id = clearing.set_mark(
            session,
            tx_id=exact,
            account_id=ledger_service.resolve_account(session, account).id if account else None,
            cleared=cleared,
            token=token,
            today=today,
        )
        session.flush()
        row = ledger_service.get_transaction(session, exact)
        side = clearing.classify(session, [row], today).get((row.id, account_id))
        mark = side.mark if side is not None else None
        transfer_state = (
            transfer_clearing.read(session, [row], today).get(row.id)
            if security.can_read(token.scopes)
            else None
        )
        return {
            "id": str(row.stable_id),
            "account_id": str(account_id),
            "clearing_status": mark.status if mark else None,
            "clearing_date": mark.date.isoformat() if mark else None,
            **({"clearing_marked": True} if mark and mark.marked else {}),
            **(
                {"transfer_clearing": transfer_state.model_dump(mode="json")}
                if transfer_state
                else {}
            ),
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def void_transaction(
    transaction_id: str,
    note: str | None = None,
    restore: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Void a row that should not count, or restore one (write scope). For a bank
    transaction the bank delivered twice (void one copy), or one it lists only
    for information and is already counted in another row (e.g. interest
    itemized beside a loan payment that includes it).

    Void only a row that should not exist at all. A row in the wrong category is
    recategorized (update_transaction); never void a row to hide a balance gap:
    reconcile_account records that. To skip a scheduled payment, prefer
    skip_instance.

    A posted row is corrected to zero: it stays in the ledger as history and a
    sync never brings it back. restore=true undoes a void (pass the void's zero
    row or the row it took out). dry_run=true checks and answers without
    writing. note is optional and shown on the voided row.

    Refused, with what to do instead, on transfers with bank transactions behind
    them, splits, trade cash, Purser's own entries, corrected rows and rows a
    match holds. A reconciliation's adjustment is voided like any row: that is
    how a reconciliation is undone.

    Details:

    note also shows in the row's history. An expected entry, or a pending manual
    transaction still waiting for its bank transaction, is skipped and takes no
    note.

    A transfer with bank transactions behind it is unlinked first, in the app. A
    posted transfer that was entered by hand or by a schedule, with no bank
    transaction behind it, can be voided. After an adjustment is voided,
    reconciling the date again posts the difference that remains."""

    def op(session: Session) -> dict[str, Any]:
        from purser import voids

        principal = _principal()
        token = _token_row(session, principal)
        supplied = uuid.UUID(transaction_id)
        if restore:
            if note is not None:
                raise ValueError("restore takes only transaction_id (and dry_run)")
            restored = transaction_identity.write(
                session,
                supplied,
                lambda exact: voids.restore(session, tx_id=exact, token=token, dry_run=dry_run),
                role="restore",
            )
            return {
                "result": "would restore" if dry_run else "restored",
                "transaction_id": str(restored.original_id),
                "restored_id": str(restored.restored_id) if restored.restored_id else None,
                "void_id": str(restored.void_id),
            }
        outcome = transaction_identity.write(
            session,
            supplied,
            lambda exact: voids.void(
                session,
                tx_id=exact,
                token=token,
                note=note,
                dry_run=dry_run,
                addressed_as=supplied,
            ),
        )
        if outcome.prior_status == "expected":
            result = "would skip" if dry_run else "skipped"
        else:
            result = "would void" if dry_run else "voided"
        out: dict[str, Any] = {
            "result": result,
            "transaction_id": str(outcome.original_id),
            "voided_id": str(outcome.voided_id) if outcome.voided_id else None,
            "void_id": str(outcome.void_id) if outcome.void_id else None,
        }
        return out

    # A dry run writes nothing (voids.void and voids.restore return before
    # any write), so the commit _run makes is empty.
    return await _run(op)


_SPLIT_EMITS = Emits(
    description=("lines[].memo",),
    amount=("amount", "lines[].amount", "lines[].candidates[].amount"),
)


def _decimal_arg(value: str | None, name: str) -> Decimal | None:
    """A decimal-string argument, None when omitted; a value that is not a
    number is refused by name."""
    from purser.ledger import LedgerError

    if value is None:
        return None
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise LedgerError(f"{name} must be a decimal string, e.g. 25.00") from exc


def _amount_choice_arg(
    amount: str | None,
    amount_from: str | None,
    estimate_from: str | None,
    estimate_count: int | None,
    lines: list[Any] | None = None,
    *,
    new: bool = False,
) -> Any:
    """A schedule's amount as the call chooses it; None when it says nothing
    about it. ``amount=""`` clears the amount, and split lines without one
    give a fixed amount their total."""
    from purser import amount_choice, schedule_lines

    value = _decimal_arg(amount or None, "amount")
    if amount_from in (None, amount_choice.FIXED) and estimate_from is None and amount is None:
        value = schedule_lines.amount_for(lines, "fixed", value)
    said = (amount, amount_from, estimate_from, estimate_count, value)
    if not new and all(v is None for v in said):
        return None
    return amount_choice.Request(
        amount_from=amount_from,
        estimate_from=estimate_from,
        estimate_count=estimate_count,
        amount=value,
        amount_set=new or amount is not None or value is not None,
    )


def _bank_texts_arg(texts: list[dict[str, Any]] | None) -> list[Any] | None:
    """A schedule's bank texts, ``{text, anywhere?}`` each."""
    from purser.core.matching import BankText
    from purser.ledger import LedgerError

    if texts is None:
        return None
    out = []
    for i, given in enumerate(texts):
        if not isinstance(given, dict) or not isinstance(given.get("text"), str):
            raise LedgerError(f"bank text {i + 1}: give {{text, anywhere?}}")
        unknown = set(given) - {"text", "anywhere"}
        if unknown:
            raise LedgerError(f"bank text {i + 1}: unknown keys {', '.join(sorted(unknown))}")
        anywhere = given.get("anywhere", False)
        if not isinstance(anywhere, bool):
            raise LedgerError(f"bank text {i + 1}: anywhere is true or false")
        out.append(BankText(given["text"], anywhere=anywhere))
    return out


def _split_lines_arg(
    session: Session, lines: list[dict[str, Any]], *, schedule: bool = False
) -> list[Any]:
    from purser import splits
    from purser.ledger import LedgerError

    # The count first, before parsing anything (splits.check_limits bounds
    # the rest once the lines are parsed).
    if len(lines) > splits.MAX_LINES:
        raise LedgerError(f"a split takes at most {splits.MAX_LINES} lines, not {len(lines)}")
    out = []
    for i, line in enumerate(lines):
        if not isinstance(line, dict) or "category" not in line or "amount" not in line:
            raise LedgerError(f"line {i + 1}: give category and amount")
        allowed = {"category", "amount", "memo", "backing_ids", "takes_difference", "tags"}
        if schedule:
            allowed.add("from_loan_terms")
        unknown = set(line) - allowed
        if unknown:
            raise LedgerError(f"line {i + 1}: unknown keys {', '.join(sorted(unknown))}")
        if not isinstance(line.get("takes_difference", False), bool):
            raise LedgerError(f"line {i + 1}: takes_difference is true or false")
        if not isinstance(line.get("from_loan_terms", False), bool):
            raise LedgerError(f"line {i + 1}: from_loan_terms is true or false")
        raw_backing = line.get("backing_ids") or []
        if not isinstance(raw_backing, list) or len(raw_backing) > splits.MAX_BACKING_ROWS:
            raise LedgerError(
                f"line {i + 1}: backing_ids is a list of at most {splits.MAX_BACKING_ROWS} ids"
            )
        if line.get("memo") is not None and not isinstance(line["memo"], str):
            raise LedgerError(f"line {i + 1}: memo is text")
        wanted = line.get("tags")
        if wanted is not None and not (
            isinstance(wanted, list) and all(isinstance(ref, str) for ref in wanted)
        ):
            raise LedgerError(f"line {i + 1}: tags is a list of tag names")
        try:
            amount = Decimal(str(line["amount"]))
            backing = tuple(uuid.UUID(str(row)) for row in raw_backing)
        except (InvalidOperation, ValueError) as exc:
            raise LedgerError(f"line {i + 1}: {exc}") from exc
        if not amount.is_finite():
            raise LedgerError(f"line {i + 1}: amount must be a finite number")
        resolved = transaction_identity.resolve_many(session, backing, role="backing")
        out.append(
            splits.LineInput(
                target=str(line["category"]),
                amount=amount,
                memo=line.get("memo"),
                backing_ids=tuple(resolved.get(row, row) for row in backing),
                backing_supplied="backing_ids" in line,
                takes_difference=line.get("takes_difference", False),
                from_loan_terms=line.get("from_loan_terms", False),
                tags=(
                    tuple(t.id for t in tag_service.resolve(session, wanted))
                    if wanted is not None
                    else None
                ),
            )
        )
    return out


def _split_out(session: Session, result: dict[str, Any], tx_id: str) -> dict[str, Any]:
    """The compact result: each line's target, amount, tags and backing; for an
    unbacked [Account] line up to three exact-amount bank transactions near the row
    that could back it (pass their ids as backing_ids)."""
    from purser import splits

    lines = []
    on_lines = {i for line in result.get("lines", []) for i in line.get("tag_ids", ())}
    named = {t.id: t.name for t in tag_service.by_ids(session, on_lines)}
    for line in result.get("lines", []):
        item: dict[str, Any] = {"category": line["target"], "amount": _amount(line["amount"])}
        if line.get("memo"):
            item["memo"] = line["memo"]
        if line.get("tag_ids"):
            item["tags"] = [named[i] for i in line["tag_ids"]]
        if line.get("takes_difference"):
            item["takes_difference"] = True
        if line["kind"] == "account":
            item["backing_ids"] = line.get("backing_ids", [])
            if not item["backing_ids"]:
                found = splits.backing_candidates(
                    session,
                    tx_id=uuid.UUID(tx_id),
                    account_ref=line["target"][1:-1],
                    amount=-line["amount"],
                    limit=3,
                )
                exact = [
                    {"id": c["id"], "date": c["date"].isoformat(), "amount": _amount(c["amount"])}
                    for c in found["candidates"]
                    if c["exact"] and not c["backing"]
                ][:3]
                if exact:
                    item["candidates"] = exact
        lines.append(item)
    out: dict[str, Any] = {
        "transaction_id": result["transaction_id"],
        "account": result["account"],
        "amount": _amount(result["amount"]),
    }
    for key in ("dry_run", "replaces_id", "status", "category"):
        if result.get(key) is not None:
            out[key] = result[key]
    if lines:
        out["lines"] = lines
    for key in ("backing_added", "backing_restored", "restored_ids"):
        if result.get(key):
            out[key] = result[key]
    return out


@audited_tool(kind="write", entity="transaction", scope="write", emits=_SPLIT_EMITS)
async def split_transaction(
    transaction_id: str, lines: list[dict[str, Any]], dry_run: bool = False
) -> dict[str, Any]:
    """Split a transaction across categories and accounts, Quicken style, or
    replace the lines of a split (write scope). lines is the WHOLE split, so
    send every line: two to 50, none zero, adding up to the row's amount
    exactly. Each is {category, amount, memo?, tags?, backing_ids?}. amount is
    in the row's sign (negative = money out). category is a category path
    (expenses.taxes.federal), or an account in brackets
    ([assets.retirement_401k]) for money that went to another account, never the
    row's own. get_transaction gives a split's present lines in this shape.
    dry_run=true validates and writes nothing.

    A paycheck deposit of 2500.00: gross income.salary 4000.00, taxes -900.00,
    [401k] -600.00 (the 401k account then shows +600.00 at once: a split entry,
    waiting for that account's own bank transaction, which Purser matches by
    itself when certain). backing_ids names that bank transaction when you know
    it.

    tags are names from list_tags for that line alone; left out, a line keeps
    those of the line it replaces ([] removes them). set_tags tags the whole
    transaction. Changing a line a bank transaction is matched to needs unmerge
    first. unsplit_transaction removes a split.

    Details:

    A memo is at most 500 characters. An account line's backing_ids name that
    account's own bank transactions (summing exactly to the line's leg, i.e. its
    amount negated; at most 50 across the lines): the line and those are
    matched, so the money counts once and they are the record on the bank's
    dates. Unnamed, the entry waits for its bank transaction, which Purser
    matches on one exact fit or offers as a split_backing suggestion; several
    entries for one bank transaction is merge_split_entries. The result lists,
    for each waiting account line, exact-amount candidates. The row keeps the
    bank's amount and transaction ID. A posted row becomes a reversal and
    replacement. A pending split changes in place. Account lines can clear on
    their own account before or after the main row. A split on a pending row
    carries only when Purser links the posted row to it. A matched manual
    transaction's lines carry. Set takes_difference=true on one category line to
    assign any difference to it. The default uses the largest category line in
    the transaction's direction. Account lines keep their amounts and clearing
    state. Edits keep compatible matched lines. Changing a matched leg requires
    a reviewed historical edit through REST, or unmerge first. A split is never
    a transfer."""

    def op(session: Session) -> dict[str, Any]:
        from purser import splits

        principal = _principal()
        token = _token_row(session, principal)
        result = transaction_identity.write(
            session,
            uuid.UUID(transaction_id),
            lambda exact: splits.split_transaction(
                session,
                tx_id=exact,
                lines=_split_lines_arg(session, lines),
                token=token,
                dry_run=dry_run,
            ),
        )
        out = _split_out(session, result, result["transaction_id"])
        if dry_run:
            session.rollback()
        return out

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=Emits(amount=("amount",)))
async def unsplit_transaction(
    transaction_id: str, category: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Remove a split (write scope): the row goes back to a single category —
    category, else the uncategorized placeholder. Refused while a match
    covers one of its lines (unmerge first). A posted split becomes a
    reversal and replacement under the same transaction ID. dry_run=true
    writes nothing."""

    def op(session: Session) -> dict[str, Any]:
        from purser import splits

        principal = _principal()
        token = _token_row(session, principal)
        result = transaction_identity.write(
            session,
            uuid.UUID(transaction_id),
            lambda exact: splits.remove_split(
                session, tx_id=exact, token=token, category_ref=category, dry_run=dry_run
            ),
        )
        out = _split_out(session, result, result["transaction_id"])
        if dry_run:
            session.rollback()
        return out

    return await _run(op)


_MERGE_EMITS = Emits(
    payee=True,
    # A merge's link_rule names its rule, or a covering one, as a sentence
    # (decision 241).
    rule_text=True,
    description=("rows[].description",),
    amount=("amount", "entries[].amount", "rows[].amount"),
)


def _entries_arg(session: Session, entries: list[dict[str, Any]]) -> list[Any]:
    from purser import merges
    from purser.ledger import LedgerError

    if len(entries) > merges.MAX_ENTRIES:
        raise LedgerError(f"at most {merges.MAX_ENTRIES} entries, not {len(entries)}")
    out = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or "transaction_id" not in entry:
            raise LedgerError(f"entry {i + 1}: give transaction_id (and line, when needed)")
        unknown = set(entry) - {"transaction_id", "line"}
        if unknown:
            raise LedgerError(f"entry {i + 1}: unknown keys {', '.join(sorted(unknown))}")
        line = entry.get("line")
        if line is not None and (not isinstance(line, int) or line < 1):
            raise LedgerError(f"entry {i + 1}: line counts from 1")
        try:
            out.append(
                merges.EntryRef(
                    transaction_identity.resolve(session, uuid.UUID(str(entry["transaction_id"]))),
                    line,
                )
            )
        except ValueError as exc:
            raise LedgerError(f"entry {i + 1}: {exc}") from exc
    return out


def _merge_out(result: dict[str, Any]) -> dict[str, Any]:
    """The compact merge: what it settles and its record."""
    out: dict[str, Any] = {
        "kind": result["kind"],
        "account": result["account"],
        "amount": _amount(result["amount"]),
        "entries": [
            {
                "transaction_id": e["transaction_id"],
                "line": e["line"],
                "date": e["date"].isoformat() if e.get("date") else None,
                "amount": _amount(e["amount"]),
            }
            for e in result.get("entries", [])
        ],
    }
    if result.get("rows"):
        out["rows"] = [
            {
                "transaction_id": r["transaction_id"],
                "date": r["date"].isoformat(),
                "amount": _amount(r["amount"]),
            }
            for r in result["rows"]
        ]
    if result.get("date"):
        out["date"] = result["date"].isoformat()
    for key in ("merge_id", "dry_run", "unmerged"):
        if result.get(key):
            out[key] = str(result[key]) if key == "merge_id" else result[key]
    return out


@contextmanager
def _merge_access(principal: Principal, *, dry_run: bool) -> Iterator[bool]:
    from purser.ledger import LedgerError

    can_read = security.can_read(list(principal.scopes))
    if dry_run and not can_read:
        raise LedgerError("Previewing a match requires read scope")
    try:
        yield can_read
    except LedgerError as exc:
        if not can_read:
            raise LedgerError("Could not apply the change to the match") from exc
        raise


def _merge_receipt(result: dict[str, Any]) -> dict[str, Any]:
    return {"merge_id": str(result["merge_id"]), "unmerged": result.get("unmerged", False)}


@audited_tool(kind="write", entity="merge", scope="write", emits=_MERGE_EMITS)
async def merge_split_entries(
    entries: list[dict[str, Any]],
    row_ids: list[str],
    account: str | None = None,
    dry_run: bool = False,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
) -> dict[str, Any]:
    """Match split entries with their bank transactions (write scope). A split
    entry is a split's [Account] line ([assets.retirement_401k] -100.00): it
    counts on that account at once, until that account's own bank transaction
    arrives. Use this when ONE bank transaction covers SEVERAL entries (a
    regular paycheck and a bonus check paid the same day, one plan contribution
    for both): Purser never matches them itself, and needs_attention (type
    split_entries) lists the combinations the evidence supports. One bank
    transaction for one entry is usually matched by Purser.

    entries: [{transaction_id, line?}] (the split; line, counting from 1, when
    the split has more than one line on the account). row_ids: the account's
    bank transactions. Their totals must be equal exactly.

    Preview with dry_run=true, which writes nothing, then match when the person
    agrees; ask before matching entries they did not name. The bank transactions
    become the record in the account's register; balances, income and spending
    do not change. unmerge undoes it exactly.

    Details:

    One sync's set of bank transactions (a feed that sends one per fund) counts
    as one. A combination is a bank transaction and the entries dated within its
    window that sum exactly to it. The record is on the bank's dates and lists
    what it covers. dry_run=true requires read scope. A write-only caller
    receives a receipt. For one entry and one bank transaction, create_rule,
    link_earlier and confirm_links make the transfer_link rule that matches
    entries like it on its own, as confirm_transfer does."""

    def op(session: Session) -> dict[str, Any]:
        from purser import link_rules
        from purser.ledger import LedgerError

        principal = _principal()
        with _merge_access(principal, dry_run=dry_run) as can_read:
            try:
                rows = [transaction_identity.resolve(session, uuid.UUID(str(r))) for r in row_ids]
            except ValueError as exc:
                raise LedgerError(f"row_ids: {exc}") from exc
            result, outcome = link_rules.merge(
                session,
                entries=_entries_arg(session, entries),
                row_ids=rows,
                account_ref=account,
                token=_token_row(session, principal),
                dry_run=dry_run,
                create_rule=create_rule,
                link_earlier=link_earlier,
                confirm_links=confirm_links,
            )
        if not can_read:
            return _merge_receipt(result)
        out = _merge_out(result)
        if outcome is not None:
            out["link_rule"] = outcome.fields(session)
        if dry_run:
            session.rollback()
        return out

    return await _run(op)


@audited_tool(kind="write", entity="merge", scope="write", emits=_MERGE_EMITS)
async def unmerge(merge_id: str, dry_run: bool = False) -> dict[str, Any]:
    """Undo a split entry's match exactly (write scope): each bank transaction gets back the
    category it had, and each split entry is back on its account, waiting
    for a bank transaction again. A one-to-one match Purser made and you undo is
    remembered: it is never matched automatically again. Also ends a
    keep_split_entries record. dry_run=true requires read scope and writes
    nothing. A write-only caller receives a receipt."""

    def op(session: Session) -> dict[str, Any]:
        from purser import merges
        from purser.ledger import LedgerError

        principal = _principal()
        try:
            merge = uuid.UUID(merge_id)
        except ValueError as exc:
            raise LedgerError(f"merge_id: {exc}") from exc
        with _merge_access(principal, dry_run=dry_run) as can_read:
            result = merges.unmerge(
                session, merge_id=merge, token=_token_row(session, principal), dry_run=dry_run
            )
        if not can_read:
            return _merge_receipt({**result, "merge_id": merge_id})
        out = _merge_out({**result, "merge_id": merge_id})
        if dry_run:
            session.rollback()
        return out

    return await _run(op)


@audited_tool(kind="write", entity="merge", scope="write", emits=_MERGE_EMITS)
async def keep_split_entries(
    entries: list[dict[str, Any]], account: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Keep split entries as they are (write scope): the account's feed will
    never send their bank transaction (a plan that does not report contributions, or
    history from before the feed: get_transaction marks such a line
    no_counterpart). They stop waiting: a brokerage's balance check is then
    free to correct them, and the account's reconciliation in the Purser UI
    stops listing them. Changes no balance. Only when
    the person says it will not come; unmerge with the returned
    merge_id takes it back. entries as for merge_split_entries; account
    (path or id) names the account whose lines are kept, needed when the
    entries' lines book to several accounts.
    A preview requires read scope. A write-only caller receives a receipt."""

    def op(session: Session) -> dict[str, Any]:
        from purser import merges

        principal = _principal()
        with _merge_access(principal, dry_run=dry_run) as can_read:
            result = merges.keep(
                session,
                entries=_entries_arg(session, entries),
                token=_token_row(session, principal),
                dry_run=dry_run,
                account_ref=account,
            )
        if not can_read:
            return _merge_receipt(result)
        out = _merge_out(result)
        if dry_run:
            session.rollback()
        return out

    return await _run(op)


@audited_tool(kind="write", entity="schedule", scope="write", emits=NOTHING)
async def create_schedule(
    account: str,
    rrule: str | None = None,
    payee: str | None = None,
    memo: str | None = None,
    amount: str | None = None,
    amount_from: str | None = None,
    estimate_from: str | None = None,
    estimate_count: int | None = None,
    statement_close_day: int | None = None,
    date_mode: str = "fixed",
    name: str | None = None,
    category: str | None = None,
    dtstart: str | None = None,
    autopost_policy: str = "auto_post",
    timing_varies: bool = False,
    counterparty_account: str | None = None,
    note: str | None = None,
    propose: bool = False,
    amount_match: str | None = None,
    within_amount: str | None = None,
    within_percent: str | None = None,
    match_days: int | None = None,
    lines: list[dict[str, Any]] | None = None,
    lines_from: str | None = None,
    on_difference: str | None = None,
    difference_target: str | None = None,
    once: bool = False,
    ends_on: str | None = None,
    payee_match: str | None = None,
    payee_match_texts: list[dict[str, Any]] | None = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description="Names from list_tags, put on every transaction the schedule enters or "
            "is matched to, beside the tags it has; a tag somebody takes off one of them stays "
            "off. A line of lines takes tags of its own: {category, amount, tags}."
        ),
    ] = None,
) -> dict[str, Any]:
    """Create a bill, income or transfer schedule, active at once. When it is your
    own idea rather than the user's request, pass propose=true (note is its
    evidence): they decide.

    payee is who is paid or pays. A bill or income takes a category; a recurring
    TRANSFER (card payment, loan payment, contribution) names the other account
    as counterparty_account instead. rrule is RFC 5545
    (FREQ=MONTHLY;BYMONTHDAY=6,20); dtstart (YYYY-MM-DD) is the last real
    occurrence. ends_on is the end: never write UNTIL. once: true, without
    rrule, is one payment on dtstart.

    amount is the account's leg: negative = money out. amount_from: fixed
    (amount) or estimate; for a CREDIT CARD payment statement_balance (the
    default without amount), current_balance, minimum_due or fixed.
    preview_schedule_payments shows what a choice would plan.

    When the bank writes the payee differently, payee_match=contains with
    payee_match_texts [{text}] names its text: a bank transaction without it
    never matches on its own. lines [{category, amount, memo, tags}] splits each
    payment, such as a paycheck. tags (from list_tags) go on every transaction
    it enters or matches. timing_varies=true: only at the person's request.

    Details:

    propose=true is for a pattern you noticed; it is refused when the account
    already has a schedule for that payee or counterparty (the error names it).
    note (200 characters or fewer) is a proposal's evidence for the person
    deciding it, such as the statement line you read; it shows on the
    suggestion's card. A direct create keeps no note.

    timing_varies=true is for purchases that move by days. The schedule waits
    for the bank transaction, matches in a cadence-based window, and counts
    future dates from a payment or a date someone set, and those dates are
    estimates. It defaults to false. date_mode is kept for older callers and has
    no effect.

    payee is required for a flat schedule unless memo is sent; memo is an
    optional free-text note. The schedule's label (its instances' description)
    is the memo, else the payee, else a transfer's counterparty account. name is
    the older single field: sent without memo it becomes a transfer's memo, a
    flat schedule's payee when payee is omitted, or otherwise its memo — prefer
    payee and memo.

    BYMONTHDAY=6,20 is semi-monthly. dtstart anchors the rrule: anchor-sensitive
    rules count from it. ends_on (YYYY-MM-DD) suits a loan's last payment. once:
    true goes without ends_on too, and requires dtstart.

    amount_from says how much. A bill, income or transfer: fixed (amount; the
    default) or estimate; a transfer to a LOAN also current_balance (all it
    owes). A payment to a CREDIT CARD: statement_balance (a closed statement;
    while the statement is open, what is charged so far plus the usual daily
    spending; the default without amount), current_balance (the next payment is
    what the card owes today), minimum_due (amount if you know it, else Purser
    estimates 40.00, or 1% of the statement when that is more) or fixed.
    estimate_from is where the estimated payments come from: last (the last
    payment, or the card's last statement), average (of the last estimate_count,
    default 3 payments or 6 statements; the default), last_year (a year
    earlier), typed (amount) or none (a card payment is planned only from what
    the card says). It does not apply to fixed or to a minimum_due with an
    amount. Under any other estimate, amount is what is planned until there are
    past payments. On a card payment either sign of amount is a payment.
    statement_close_day (1-31) is the day the card's statement closes, saved on
    the card itself; without one (card_statement_cycle suggests it) every
    payment by statement takes estimate_from.

    A recurring transfer's instances are two-leg expected transfers. The
    schedule is itself the signal that links its bank transactions (the same two
    accounts, the instance amount or, when estimated, any amount_match allows,
    both sides within the household's transfer window of the instance — also
    when the sides post on different days), and the confirmed transfer matches
    the instance once.

    amount_match says how far a bank transaction's amount may differ for the
    match to be certain: exact = the same amount; within = at most within_amount
    (money) or within_percent of the scheduled amount; any = any amount. Unset:
    exact for a fixed amount, any for an estimated one (utilities, interest,
    card payments sized from a statement). The bank's text must agree
    (payee_match), the dates must be within match_days (0-5, default 3), and
    nothing else may meet the same criteria. A certain match is automatic unless
    the household's matching option is Recommend; anything else waits as a
    kind='match' suggestion, review_reason price_changed when only the amount
    differs: after accepting it, set the new amount with
    update_schedule(amount=...) if the price changed. A proposal keeps the
    amount_match it is sent (unset: the kind's default). The answer names the
    schedule's amount_match. autopost_policy defaults to auto_post, which enters
    an occurrence on its due date. Use wait_for_match to leave it planned until
    enter_instance or a bank match.

    payee_match is contains (any of payee_match_texts, 1 to 10 of {text,
    anywhere?}, is in the bank transaction's payee or description as whole
    words; anywhere=true also finds it inside a longer word and needs 4 or more
    letters or digits) or equals (its one text is the whole payee or
    description); case and punctuation are ignored. Unset: automatic, the payee
    as whole words in the bank's text.

    lines splits each matched bank transaction, as split_transaction's lines
    ({category, amount, memo}; two or more): a paycheck's gross, taxes and
    [401k]. Or lines_from=<transaction id> copies a split on the account. A
    fixed schedule sent lines without amount expects their total. Set
    from_loan_terms=true on the [Loan] and its interest category lines to
    calculate the pair at entry. Their amounts set the combined payment.
    on_difference says where a differing bank amount goes: uncategorized
    (default; an extra line with no category, so the transaction asks for
    review), line (onto the line difference_target names, else the largest in
    the row's direction; the default when a line is marked takes_difference, a
    target is named or a line pays a loan), category (an extra line to the
    category difference_target names) or ask (a split card to accept or edit).
    The occurrence stays one row in category, so forecasts and budgets are
    unchanged."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger, schedule_lines
        from purser import schedules as service

        principal = _principal()
        token = _token_row(session, principal)
        wanted = schedule_lines.requested(
            session,
            account=ledger.resolve_account(session, account),
            lines=_split_lines_arg(session, lines, schedule=True) if lines is not None else None,
            lines_from=transaction_identity.resolve(session, uuid.UUID(lines_from))
            if lines_from
            else None,
        )
        if propose and (wanted or on_difference or difference_target):
            raise ledger.LedgerError(
                "a proposal carries no lines; give them once the schedule exists"
            )
        schedule = service.create_schedule(
            session,
            name=name,
            account_ref=account,
            rrule=rrule,
            date_mode=date_mode,
            choice=_amount_choice_arg(
                amount or None, amount_from, estimate_from, estimate_count, wanted, new=True
            ),
            statement_close_day=statement_close_day,
            statement_close_day_set=statement_close_day is not None,
            payee_name=payee,
            memo=memo,
            category_path=category,
            autopost_policy=autopost_policy,
            timing_varies=timing_varies,
            dtstart=date_type.fromisoformat(dtstart) if dtstart else None,
            counterparty_account_ref=counterparty_account,
            source="agent",
            token=token,
            note=note,
            propose=propose,
            amount_match=amount_match,
            within_amount=_decimal_arg(within_amount, "within_amount"),
            within_percent=_decimal_arg(within_percent, "within_percent"),
            match_days=match_days,
            payee_match=payee_match,
            payee_match_texts=_bank_texts_arg(payee_match_texts),
            once=once,
            ends_on=date_type.fromisoformat(ends_on) if ends_on else None,
            lines=wanted,
            on_difference=on_difference,
            difference_target=difference_target or None,
            difference_sent=difference_target is not None,
            tag_list=tag_service.resolve(session, tags or []),
        )
        if isinstance(schedule, Suggestion):
            # propose=true: the draft landed in the inbox (#233).
            return {
                "id": str(schedule.id),
                "status": "proposed",
                "suggestion_id": str(schedule.id),
                "next_due": None,
                # Decision 197: the option the accepted schedule gets.
                "amount_match": amount_match
                or service.default_amount_match(schedule.draft["amount_type"], None),
            }
        return {
            "id": str(schedule.id),
            "status": schedule.status,
            "next_due": schedule.next_due.isoformat() if schedule.next_due else None,
            "lines": len(schedule.lines),
            **service.amount_fields(session, schedule),
            "amount_match": schedule.amount_match,
            "autopost_policy": schedule.autopost_policy,
            "timing_varies": schedule.timing_varies,
            **({"tags": [t.name for t in tag_service.ordered(schedule.tags)]} if tags else {}),
        }

    return await _run(op)


@audited_tool(kind="write", entity="schedule", scope="write", emits=NOTHING)
async def update_schedule(
    schedule_id: str,
    name: str | None = None,
    rrule: str | None = None,
    dtstart: str | None = None,
    amount: str | None = None,
    amount_from: str | None = None,
    estimate_from: str | None = None,
    estimate_count: int | None = None,
    statement_close_day: int | None = None,
    date_mode: str | None = None,
    payee: str | None = None,
    memo: str | None = None,
    category: str | None = None,
    autopost_policy: str | None = None,
    timing_varies: bool | None = None,
    counterparty_account: str | None = None,
    amount_match: str | None = None,
    within_amount: str | None = None,
    within_percent: str | None = None,
    match_days: int | None = None,
    lines: list[dict[str, Any]] | None = None,
    lines_from: str | None = None,
    on_difference: str | None = None,
    difference_target: str | None = None,
    once: bool = False,
    ends_on: str | None = None,
    payee_match: str | None = None,
    payee_match_texts: list[dict[str, Any]] | None = None,
    add_payee_match_text: str | None = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description="The schedule's whole list from now on, names from list_tags; [] clears "
            "it. Its upcoming payments follow, transactions already entered do not. In lines, a "
            "line sent without tags keeps those of the line it replaces."
        ),
    ] = None,
    propose: bool = False,
    note: Annotated[str | None, Field(max_length=200)] = None,
) -> dict[str, Any]:
    """Edit a schedule (write scope); only the fields sent change. Its planned
    payments follow; ones the user has overridden ("pinned") keep their amounts
    and dates. When the edit is your own idea, pass propose=true (and a note):
    the person decides.

    Fields are create_schedule's. amount is the account's leg (negative = money
    out). rrule replaces the whole rule; ends_on (YYYY-MM-DD) sets the end, ""
    removes it. category and counterparty_account are mutually exclusive:
    sending one switches the schedule between a flat payment and a transfer.

    When the bank writes the payee differently, add_payee_match_text adds one
    whole-word text (such as the bank_text.offer a match answers with) and keeps
    what matches now; payee_match_texts replaces the list. amount_match is
    exact, within (with within_amount or within_percent) or any: change it only
    when the user asks.

    lines replaces ALL the split lines ([] clears them). tags is the schedule's
    WHOLE list from now on (names from list_tags; [] clears it), put on every
    transaction it enters or matches: never tag its payments one by one. For one
    payment only, use override_instance or skip_instance; to stop the schedule,
    end_schedule.

    Details:

    "" clears payee or memo; a flat schedule keeps at least one. When live
    instances follow the new rule, slots it no longer produces are dropped,
    amounts re-estimated and missing slots added. Moving ends_on drops expected
    occurrences after it and keeps the rest of the rule. Accepting a proposed
    edit applies the displayed changes to this schedule. A new payee or memo
    relabels every live instance, pinned ones too, whose description or payee
    still equals the old one (`relabeled` counts them); labels set by hand stay.
    amount_from, estimate_from, estimate_count and amount decide how much (see
    create_schedule): one not sent keeps its value, amount="" clears the amount
    (a minimum due Purser is to estimate), and statement_close_day sets the
    card's own closing day (update_account clears it; not with propose).
    amount_match replaces the tolerance with the one sent beside it. A new
    payee, amount_match, match_days or bank text decides the schedule's waiting
    match proposals again at once: one that now meets all three criteria is
    matched (`auto_confirmed` counts them), one they no longer support is
    withdrawn. An edit that switches between a fixed amount and any other
    amount_from and sends no amount_match takes the new kind's default. A new
    fixed amount emits recurring.price_changed. payee_match and
    payee_match_texts are create_schedule's (automatic clears the texts, a list
    replaces them). add_payee_match_text goes without those two and keeps the
    payee, or the old text, as the first text: the rule becomes contains. lines,
    lines_from, on_difference and difference_target are create_schedule's (a
    schedule that has lines keeps its on_difference); difference_target=""
    clears the target; one call gives a paycheck its lines (lines_from=<its
    split row>). once: true makes it one payment on dtstart (required with it).

    Set timing_varies at the person's request. True waits for the bank
    transaction and uses the cadence's window. False returns to the saved entry
    policy and match_days. Omit it to keep the choice."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger, schedule_changes, schedule_lines
        from purser import schedules as service
        from purser.core import forecasting as core_forecasting

        principal = _principal()
        current = service.get_schedule(session, uuid.UUID(schedule_id), lock=True)
        wanted = schedule_lines.requested(
            session,
            account=ledger.resolve_account(session, str(current.account_id)),
            lines=_split_lines_arg(session, lines, schedule=True) if lines is not None else None,
            lines_from=transaction_identity.resolve(session, uuid.UUID(lines_from))
            if lines_from
            else None,
        )
        updated = schedule_changes.submit(
            session,
            schedule_id=uuid.UUID(schedule_id),
            token=_token_row(session, principal),
            propose_only=propose,
            note=note,
            name=name,
            rrule=rrule,
            dtstart=date_type.fromisoformat(dtstart) if dtstart else None,
            date_mode=date_mode,
            choice=_amount_choice_arg(
                amount,
                amount_from,
                estimate_from,
                estimate_count,
                wanted if amount_from is not None or current.amount_type == "fixed" else None,
            ),
            statement_close_day=statement_close_day,
            statement_close_day_set=statement_close_day is not None,
            category_path=category,
            payee_name=payee,
            memo=memo,
            autopost_policy=autopost_policy,
            timing_varies=timing_varies,
            counterparty_account_ref=counterparty_account,
            amount_match=amount_match,
            within_amount=_decimal_arg(within_amount, "within_amount"),
            within_percent=_decimal_arg(within_percent, "within_percent"),
            match_days=match_days,
            payee_match=payee_match,
            payee_match_texts=_bank_texts_arg(payee_match_texts),
            add_payee_match_text=add_payee_match_text,
            once=once,
            ends_on=date_type.fromisoformat(ends_on) if ends_on else None,
            ends_on_set=ends_on is not None,
            lines=wanted,
            on_difference=on_difference,
            difference_target=difference_target or None,
            difference_sent=difference_target is not None,
            tag_list=tag_service.resolve(session, tags) if tags is not None else None,
        )
        if isinstance(updated, Suggestion):
            return {
                "id": str(updated.id),
                "suggestion_id": str(updated.id),
                "kind": "schedule_update",
                "status": "proposed",
                "source": updated.source,
                "headline": "Proposed schedule change",
            }
        schedule = updated.schedule
        return {
            "id": str(schedule.id),
            "status": schedule.status,
            "lines": len(schedule.lines),
            "on_difference": schedule.on_difference,
            **service.amount_fields(session, schedule),
            "amount_match": schedule.amount_match,
            "payee_match": schedule.payee_match,
            "payee_match_texts": len(schedule.payee_match_texts or ()),
            "autopost_policy": schedule.autopost_policy,
            "timing_varies": schedule.timing_varies,
            **({"tags": [t.name for t in tag_service.ordered(schedule.tags)]} if tags else {}),
            "auto_confirmed": updated.auto_confirmed,
            "rrule": schedule.rrule,
            "dtstart": schedule.dtstart.isoformat(),
            "once": core_forecasting.is_once(schedule.rrule),
            "ends_on": str(ends) if (ends := core_forecasting.rule_until(schedule.rrule)) else None,
            "next_due": schedule.next_due.isoformat() if schedule.next_due else None,
            "instances": len(service.list_instances(session, schedule)),
            "relabeled": updated.relabeled,
        }

    return await _run(op)


@audited_tool(kind="write", entity="schedule", scope="write", emits=NOTHING)
async def end_schedule(schedule_id: str, action: str = "end") -> dict[str, Any]:
    """Pause, resume or end a schedule (write scope). action=pause stops
    expecting it (live unedited instances are dropped); action=resume makes a
    paused schedule active again and brings its instances back; action=end is
    terminal — history and matched instances stay, and an ended schedule
    cannot be resumed. A schedule waiting to be confirmed is a suggestion,
    not a schedule: decide it with decide_suggestion."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedules as service

        principal = _principal()
        token = _token_row(session, principal)
        if action == "pause":
            schedule = service.pause_schedule(
                session, schedule_id=uuid.UUID(schedule_id), token=token
            )
        elif action == "resume":
            schedule = service.resume_schedule(
                session, schedule_id=uuid.UUID(schedule_id), token=token
            )
        elif action == "end":
            schedule = service.end_schedule(
                session, schedule_id=uuid.UUID(schedule_id), token=token
            )
        else:
            raise ValueError("action must be pause | resume | end")
        return {
            "id": str(schedule.id),
            "status": schedule.status,
            "next_due": schedule.next_due.isoformat() if schedule.next_due else None,
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def enter_instance(transaction_id: str) -> dict[str, Any]:
    """Book a planned scheduled transaction as pending (write scope).
    A live match proposal keeps the transaction planned and returns status=expected."""

    def op(session: Session) -> dict[str, Any]:
        from purser import due_entries

        principal = _principal()
        token = _token_row(session, principal)
        tx = transaction_identity.write(
            session,
            uuid.UUID(transaction_id),
            lambda exact: due_entries.enter(session, tx_id=exact, token=token),
            role="occurrence",
        )
        return {"transaction_id": str(tx.id), "status": tx.status}

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def skip_instance(transaction_id: str) -> dict[str, Any]:
    """Skip one occurrence of a schedule (write scope): the expected instance
    is voided and its slot stays filled, so it does not come back — use it for
    "not this month". The schedule itself is untouched."""

    def op(session: Session) -> dict[str, Any]:
        from purser import expected

        principal = _principal()
        tx = expected.skip(
            session,
            tx_id=transaction_identity.resolve(
                session, uuid.UUID(transaction_id), role="occurrence"
            ),
            token=_token_row(session, principal),
            schedule_only=True,
        )
        return {"transaction_id": str(tx.id), "status": tx.status}

    return await _run(op)


@audited_tool(
    kind="write",
    entity="transaction",
    scope="write",
    emits=Emits(amount=("amount", "change_note"), description=("change_note",)),
)
async def override_instance(
    transaction_id: str,
    amount: str | None = None,
    date: str | None = None,
    note: Annotated[str | None, Field(max_length=200)] = None,
) -> dict[str, Any]:
    """Override one occurrence of a schedule: a different amount ("this card
    payment is 8,067.37") and/or date ("it lands on the 3rd this month").
    The instance becomes pinned — the rule's estimate refresh and edits never
    touch it again. date is YYYY-MM-DD. amount is the schedule account's leg,
    in the schedule's sign (a card payment from checking: -8067.37); on a
    transfer schedule both legs move. Set an amount only when it is known: it
    then shows as known, not as an estimate. A credit card's statement balance
    goes to record_statement_balance instead: it addresses the payment by
    card and due date and keeps the statement on the instance. Send a note
    on its own to explain the existing plan without pinning it."""

    def op(session: Session) -> dict[str, Any]:
        from purser import due_entries
        from purser import ledger as ledger_service

        principal = _principal()
        tx = ledger_service.get_transaction(
            session, transaction_identity.resolve(session, uuid.UUID(transaction_id))
        )
        new_date = date_type.fromisoformat(date) if date else None
        if due_entries.is_plan(tx) and tx.schedule_id is not None:
            if new_date is not None:
                due_entries.lock_entry_accounts(session, tx)
            due_entries.lock_schedule(session, tx.schedule_id)
        tx = ledger_service.lock_transaction(session, tx.id)
        if not due_entries.is_plan(tx):
            raise ValueError("not a live schedule instance")
        tx = ledger_service.update_transaction(
            session,
            tx_id=tx.id,
            token=_token_row(session, principal),
            amount=Decimal(amount) if amount is not None else None,
            date=new_date,
            change_note=note,
        )
        schedule = session.get(Schedule, tx.schedule_id)
        leg = next(
            (
                p
                for p in tx.postings
                if schedule is not None and p.account_id == schedule.account_id
            ),
            None,
        )
        return {
            "transaction_id": str(tx.id),
            "date": tx.date.isoformat(),
            "amount": str(leg.amount) if leg is not None else None,
            "pinned": tx.schedule_pinned_at is not None,
            **({"change_note": tx.change_note} if tx.change_note else {}),
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=Emits(amount=("amount",)))
async def reset_instance(transaction_id: str) -> dict[str, Any]:
    """Undo an override (write scope): the instance is unpinned and gets
    back the rule's date (its slot), name, payee and current estimate, then
    follows the rule again. If the rule no longer has that slot, or
    estimates nothing, the instance is dropped instead (status void)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedules as service

        principal = _principal()
        tx = service.reset_instance(
            session,
            tx_id=transaction_identity.resolve(session, uuid.UUID(transaction_id)),
            token=_token_row(session, principal),
        )
        schedule = session.get(Schedule, tx.schedule_id)
        leg = next(
            (
                p
                for p in tx.postings
                if schedule is not None and p.account_id == schedule.account_id
            ),
            None,
        )
        return {
            "transaction_id": str(tx.id),
            "status": tx.status,
            "date": tx.date.isoformat(),
            "amount": str(leg.amount) if leg is not None else None,
            "pinned": tx.schedule_pinned_at is not None,
        }

    return await _run(op)


@audited_tool(
    kind="write",
    entity="transaction",
    scope="write",
    emits=Emits(
        narrative=True,
        amount=("amount", "previous_amount"),
        balance=("statement_balance", "minimum_due"),
    ),
)
async def record_statement_balance(
    statement_balance: str,
    account: str,
    due_date: str,
    statement_date: str | None = None,
    minimum_due: str | None = None,
) -> dict[str, Any]:
    """Record a credit card's statement balance against the payment it is due on
    (write scope). Use it for a card statement email or notice ("your Example
    Card statement balance is $8,347.00, payment due Oct 19"): account is the
    card (path or id), statement_balance the figure as printed (the amount owed,
    positive), due_date the payment due date (YYYY-MM-DD). Pass statement_date
    (the closing date) and minimum_due whenever the statement gives them.

    One call: the card's live payment instance due nearest due_date (within 14
    days) takes the statement balance on both legs and is pinned, so no estimate
    moves it any more. Recording again replaces the figure; reset_instance hands
    the payment back to the rule's estimate. Credit cards only: for a loan
    payment or any other bill, use override_instance.

    close_day_hint in the result means the statement's day differs from the
    card's statement_close_day and says what to set with update_account: nothing
    is changed for you, so tell the person.

    Details:

    forecast_balance shows the payment with basis 'statement'.

    minimum_due is the statement's minimum payment: a schedule whose amount_from
    is minimum_due pays it, and one that pays a fixed sum pays at most the
    statement. On a card with no closing day statement_date feeds
    card_statement_cycle's suggestion."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedules as service

        principal = _principal()
        try:
            figure = Decimal(statement_balance)
        except InvalidOperation as exc:
            raise ValueError("statement_balance must be a decimal string") from exc
        try:
            minimum = Decimal(minimum_due) if minimum_due is not None else None
        except InvalidOperation as exc:
            raise ValueError("minimum_due must be a decimal string") from exc
        recorded = service.record_statement_balance(
            session,
            token=_token_row(session, principal),
            statement_balance=figure,
            statement_date=date_type.fromisoformat(statement_date) if statement_date else None,
            account_ref=account,
            due_date=date_type.fromisoformat(due_date),
            minimum_due=minimum,
        )
        tx, row = recorded.tx, recorded.statement
        extra: dict[str, Any] = {}
        if row.minimum_due is not None:
            extra["minimum_due"] = _amount(row.minimum_due)
        if recorded.close_day_hint is not None:
            extra["close_day_hint"] = recorded.close_day_hint
        return {
            **extra,
            "transaction_id": str(tx.id),
            "schedule": recorded.schedule.name,
            "date": tx.date.isoformat(),
            "amount": _amount(recorded.amount),
            "previous_amount": _amount(recorded.previous_amount),
            "statement_balance": _amount(row.statement_balance),
            "statement_date": row.statement_date.isoformat() if row.statement_date else None,
            "basis": service.instance_basis(recorded.schedule, tx, row),
            "pinned": tx.schedule_pinned_at is not None,
        }

    return await _run(op)


@audited_tool(
    kind="write",
    entity="match",
    scope="write",
    emits=Emits(description=("bank_text.offer",), amount=("variance",)),
)
async def match(
    expected_id: str,
    posted_id: str,
    difference_category: str | None = None,
    keep_for_schedule: bool = False,
) -> dict[str, Any]:
    """Match an expected or due pending transaction (expected_id) to its bank
    transaction (posted_id), when the person agrees (write scope).
    payment_candidates lists the bank transactions to choose from; for a match
    Purser proposed, posted_id is the proposed_posted_id of list_unmatched,
    which confirms it in place. An explicit match pairs them however late or
    different the amount, a pair whose proposal was rejected too. A bank
    transaction proposed for a different transaction is refused, naming it.

    When the answer carries bank_text{schedule_id, offer}, the bank's text is
    not one the schedule looks for: ask the person whether to match it next time
    too, then update_schedule(add_payee_match_text=...). Trim the offer to the
    words that name the payee ("ACH DEBIT" alone is in every direct debit).

    difference_category (id or path) puts this match's difference from the
    schedule's split lines there instead. keep_for_schedule=true also makes it
    the schedule's from now on: only when the person said so.

    Details:

    Open proposals also wait in list_suggestions (kind='match'), decided with
    decide_suggestion. An exact amount match applies a manual transaction's
    split to the bank transaction, and a match at a different amount keeps the
    bank transaction's category. Scheduled occurrences use the schedule's split
    rules. difference_category goes on the line that has the category, else on
    one added line; refused when there is no such difference. For a flat
    transaction, an existing bank category chosen by a person or agent takes
    priority."""

    def op(session: Session) -> dict[str, Any]:
        from purser import match_criteria
        from purser import matching as service

        token = _token_row(session, _principal())
        expected = transaction_identity.resolve(session, uuid.UUID(expected_id))
        posted = transaction_identity.resolve(session, uuid.UUID(posted_id))
        outcome = match_criteria.text_outcome(session, expected_id=expected, posted_id=posted)
        m = service.manual_match(
            session,
            expected_id=expected,
            posted_id=posted,
            token=token,
            difference=service.difference_choice(difference_category, keep_for_schedule),
        )
        return {
            "match_id": str(m.id),
            "state": m.state,
            "variance": _amount(m.variance),
            **_bank_text_out(token, outcome),
        }

    return await _run(op)


@audited_tool(
    kind="write",
    entity="transaction",
    scope="write",
    emits=Emits(payee=True, rule_text=True),
)
async def confirm_transfer(
    outgoing_id: str,
    incoming_id: str,
    remainder_category: str | None = None,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
) -> dict[str, Any]:
    """Confirm two bank transactions of opposite amounts on two accounts as one
    transfer, when the person agrees (write scope): outgoing_id is the money-out
    row, incoming_id the money-in row, whatever their dates. Purser links pairs
    that carry a clear sign of a transfer by itself; this is for the rest.
    Either id may be a transfer waiting for its other side: the bank transaction
    then joins it. When the pair is NOT a transfer, reject its card
    (decide_suggestion) instead.

    Split loan payment: when the cash leg pays more than the principal leg the
    loan account shows, pass remainder_category = the expense category for the
    rest (e.g. expenses.fees.interest). Both bank legs keep their exact amounts.

    When the answer says repeats=true, with a drafted rule as a sentence, ask
    the person whether to link pairs like this automatically from now on.
    create_rule=true makes that rule, active from this pair's date, only on
    their yes; link_earlier=true with confirm_links=N also links the earlier
    pairs it covers (preview_link_rule answers repeats, and N as earlier, before
    you link).

    Details:

    Posted cross-account pairs within the household's transfer window (5 days
    unless changed in Settings) that carry a transfer signal (a transfer
    keyword, the counterparty account's name, a transfer_link rule, or an
    instance of an active transfer schedule) auto-link at import and in the
    nightly sweep, unless the household's matching option is Recommend; pairs
    WITHOUT a signal, and every pair under Recommend, stay candidates and need
    this explicit confirm, as do pairs up to 7 days apart; this confirm takes
    any pair, whatever its dates (a recent pair of POSTED rows also waits in
    list_suggestions as a kind='transfer_pair' card, which decide_suggestion
    accepts the same way or rejects as not a transfer; confirming the pair here
    accepts its card — a pair with a pending row has no card). A row already
    matched to an expected transfer still pairs with that transfer's other side,
    and the match moves onto the confirmed transfer. An id of a row corrected
    since you read it (the categorize pass corrects uncategorized posted rows)
    is followed to its replacement, the same bank line.

    Split loan payment: the rest is interest or fees. The difference becomes one
    posting to that category, and no full-payment loan leg is invented. The
    incoming (principal) amount must be positive and smaller than the outgoing
    (cash) amount; the result then also carries remainder and
    remainder_category. Never automatic; unlinking the transfer restores both
    bank transactions.

    A rule to link pairs like this: repeats is true when the pattern repeats
    (the payee was on another transfer of the pair in the last 400 days, or the
    rule would link another pair now). create_rule=true answers the
    transfer_link rule's rule_id; link_earlier=true with confirm_links=N starts
    it with no date and links every pair it covers now, later ones included
    (preview_link_rule answers N as earlier). No second rule when one covers the
    pair (covered_by)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import matching as service

        principal = _principal()
        merged, outcome = service.confirm_transfer_linked(
            session,
            outgoing_id=transaction_identity.resolve(session, uuid.UUID(outgoing_id)),
            incoming_id=transaction_identity.resolve(session, uuid.UUID(incoming_id)),
            token=_token_row(session, principal),
            remainder_category_ref=remainder_category,
            create_rule=create_rule,
            link_earlier=link_earlier,
            confirm_links=confirm_links,
        )
        return service.transfer_confirmation(session, merged, outcome)

    return await _run(op)


@audited_tool(kind="write", entity="account", scope="write", emits=Emits(amount=("credit_limit",)))
async def update_account(
    account: str,
    name: str | None = None,
    description: str | None = None,
    hidden: bool | None = None,
    favorite: bool | None = None,
    min_balance: str | None = None,
    credit_limit: str | None = None,
    asset_kind: str | None = None,
    secured_by: str | None = None,
    revalue_after_days: int | None = None,
    balance_true_up: bool | None = None,
    statement_close_day: int | None = None,
    investment_kind: str | None = None,
    investment_group: str | None = None,
    tax_treatment: str | None = None,
    feed_cost_basis: str | None = None,
    lot_method: str | None = None,
    type: str | None = None,
    transfer_alert_days: transfer_alerts.StrictAlertInput | None = None,
    feed_invert: bool | None = None,
    feed_start: str | None = None,
) -> dict[str, Any]:
    """Change a real account (write scope); only the fields sent change, and ""
    clears description, min_balance, credit_limit and secured_by.

    name is the display name only: the path never changes, so nothing that
    refers to the account breaks. hidden=true hides it in the app's account list
    only. min_balance is the floor of a checking, savings or cash account, a
    decimal string in ledger sign: "warn me if checking goes under $500" is
    min_balance="500.00". credit_limit is a positive decimal string, credit
    cards only. statement_close_day (1 to 31, 0 clears) is the day a card's
    statement closes: only when the user confirms it or a statement says so.
    investment_kind says what a brokerage account is: brokerage, stock_plan,
    traditional_ira, roth_ira, 401k, roth_401k, hsa, 529 or other. type changes
    only among checking, savings and cash. transfer_alert_days is 3, 7, 14, 30,
    0 (never) or "default".

    feed_invert, feed_start and feed_cost_basis change what the bank feed brings
    from now on and need an admin token: without one, ask the person to set them
    under Account settings -> Bank feed. Categories are renamed in the app, not
    here, and so is moving an account to another path.

    Details:

    Checking, savings and cash behave alike: changing type among them changes
    only the icon; a credit card, loan, property or brokerage account keeps its
    type. Set it when the person says an account is really savings, say.
    investment_kind 401k is a 403(b) too. The kind fills investment_group
    (brokerage, retirement, other: the heading the account sits under) and
    tax_treatment (taxable, tax_deferred, tax_free) with the kind's own unless
    you send them too; send either alone to change just that (an account outside
    the US, an HSA kept as retirement money). Set the kind when the person tells
    you what an account is; they show in list_accounts. lot_method, on a
    brokerage account, is the lots a record_sale that names none draws on when
    every share is in a lot that day: fifo (first in, the default), lifo (last
    in) or hifo (highest cost per share); set it when the person says which lots
    their broker sells first. asset_kind sets what a hand-valued asset (type
    property) is: house, land, car, boat, rv, jewelry, art, equipment or other
    (a label and an icon only). secured_by, on a loan, names the hand-valued
    asset that secures it (its path or id), so the asset reports its equity.
    revalue_after_days, on an asset, is how many days its value may go without
    an update before Purser calls it stale (asset.stale,
    whats_new.stale_assets); 0 turns that off. transfer_alert_days counts ledger
    days; sending the current default value or "default" follows the account's
    connection. The answer gives the effective value, whether it follows the
    default, and the choices. balance_true_up, on a brokerage account whose
    holdings come from the feed, switches the balance true-up (on by default):
    after each sync Purser posts a labelled "Balance adjustment" against
    Securities trade so the account's cash plus holdings equal the balance the
    broker reported in the same fetch (it covers a buy the broker never sent).
    false stops future adjustments; past ones stay. feed_cost_basis, on a
    brokerage account, says what its feed's cost basis is when it is neither
    shares x purchase price nor the purchase price itself: total (the default),
    per_share (Purser multiplies it by the shares) or ignore (stored as unknown,
    so no gain is shown). Set it when the person says the bank's basis is per
    share or wrong, e.g. a gain near 100% on every line. It applies from the
    next sync. feed_invert reverses future bank amounts when true. feed_start
    sets the inclusive start date for future imports (YYYY-MM-DD, or empty for
    available history). Confirm the date change with the person. Their existing
    register entries stay. Tools, rules and outside integrations find the
    account by its path, not its name. The name is also what transfer auto-link
    looks for in bank text (a row that mentions the counterparty account's name
    is a transfer signal), so a rename changes which bank descriptions link to
    the account. A hidden account still syncs, counts in net worth, and is
    listed by list_accounts with hidden=true. favorite=true lists it first in
    its group in the app, for everyone who signs in. With a min_balance, each
    night Purser projects the next 30 days and emits a forecast.shortfall event
    when the projection drops below the floor. With a credit_limit (in the
    card's currency), the nightly forecast emits forecast.shortfall when the
    projected amount owed goes over it. A statement_close_day past a month's end
    means its last day. With it, payments to the card whose schedule pays the
    statement balance or the minimum due are sized from its statements, and
    resized at once. card_statement_cycle suggests the day from the card's
    history."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service

        principal = _principal()
        sent = (
            name,
            description,
            hidden,
            favorite,
            min_balance,
            credit_limit,
            asset_kind,
            secured_by,
            revalue_after_days,
            balance_true_up,
            statement_close_day,
            investment_kind,
            investment_group,
            tax_treatment,
            feed_cost_basis,
            lot_method,
            type,
            transfer_alert_days,
            feed_invert,
            feed_start,
        )
        if all(v is None for v in sent):
            raise ValueError(
                "nothing to change: pass name, description, hidden, favorite, min_balance, "
                "credit_limit, asset_kind, secured_by, revalue_after_days, balance_true_up, "
                "statement_close_day, investment_kind, investment_group, tax_treatment, "
                "feed_cost_basis, lot_method, type, transfer_alert_days, feed_invert or feed_start"
            )
        if any(value is not None for value in (feed_cost_basis, feed_invert, feed_start)):
            if security.is_admin(list(principal.scopes)) and not principal.may_administer:
                raise McpAuthError(BROWSER_ONLY)
            if not _acts_as_admin(principal):
                raise ValueError(
                    "Bank feed settings need an admin token: ask the person to change them "
                    "under Account settings → Bank feed"
                )
        if name is not None and not name.strip():
            raise ValueError("name must not be empty")
        floor: Decimal | None = None
        if min_balance is not None and min_balance.strip():
            try:
                floor = Decimal(min_balance.strip())
            except InvalidOperation as exc:
                raise ValueError(
                    'min_balance must be a decimal string such as "500.00", or "" to clear it'
                ) from exc
        target = ledger_service.resolve_account(session, account)
        if target.is_virtual:
            raise ledger_service.LedgerError(
                f"{target.path} is a category; categories are renamed in the app"
            )
        updated = ledger_service.update_account(
            session,
            account_id=target.id,
            name=name.strip() if name is not None else None,
            description=description,
            hidden=hidden,
            favorite=favorite,
            min_balance=floor,
            min_balance_set=min_balance is not None,
            credit_limit=_decimal_arg(credit_limit.strip() or None, "credit_limit")
            if credit_limit is not None
            else None,
            credit_limit_set=credit_limit is not None,
            balance_true_up=balance_true_up,
            feed_cost_basis=feed_cost_basis,
            feed_invert=feed_invert,
            feed_start=date_type.fromisoformat(feed_start) if feed_start else None,
            feed_start_set=feed_start is not None,
            statement_close_day=statement_close_day or None,
            statement_close_day_set=statement_close_day is not None,
            investment_kind=investment_kind,
            investment_group=investment_group,
            tax_treatment=tax_treatment,
            lot_method=lot_method,
            account_type=type.strip().lower() if type is not None else None,
            transfer_alert_days=transfer_alert_days,
            actor_token_id=principal.token_id,
        )
        from purser import assets as assets_service

        out: dict[str, Any] = {
            "id": str(updated.id),
            "path": updated.path,
            "name": updated.name,
            "type": updated.type,
            "hidden": updated.hidden_at is not None,
            "favorite": updated.favorite_at is not None,
            "min_balance": _amount(updated.min_balance),
            "transfer_alert": transfer_alerts.settings(updated),
        }
        if feed_start is not None:
            out["feed_start"] = updated.feed_start.isoformat() if updated.feed_start else None
        if feed_invert is not None:
            out["feed_invert"] = updated.feed_invert
        if updated.type == "brokerage":
            out["balance_true_up"] = updated.balance_true_up
            out["investment_kind"] = updated.investment_kind
            out["investment_group"] = updated.investment_group
            out["tax_treatment"] = updated.tax_treatment
            out["feed_cost_basis"] = updated.feed_cost_basis
            out["lot_method"] = updated.lot_method
        if updated.type == "credit_card":
            out["statement_close_day"] = updated.statement_close_day
            out["credit_limit"] = _amount(updated.credit_limit)
        if asset_kind is not None or revalue_after_days is not None:
            row = assets_service.update_details(
                session,
                account=updated,
                kind=asset_kind.strip().lower() if asset_kind is not None else None,
                revalue_after_days=revalue_after_days or None,
                revalue_after_days_set=revalue_after_days is not None,
                actor_token_id=principal.token_id,
            )
            out["asset_kind"] = row.kind
            out["revalue_after_days"] = row.revalue_after_days
        if secured_by is not None:
            asset = (
                ledger_service.resolve_account(session, secured_by.strip())
                if secured_by.strip()
                else None
            )
            assets_service.secure_loan(
                session,
                loan=updated,
                asset_id=asset.id if asset else None,
                actor_token_id=principal.token_id,
            )
            out["secured_by"] = asset.path if asset else None
        return out

    return await _run(op)


@audited_tool(kind="write", entity="account", scope="write", emits=NOTHING)
async def reopen_account(account: str) -> dict[str, Any]:
    """Reopen a closed account (write scope), so it takes new transactions
    and changes again: the way on when a write the person wants is refused
    because the account is closed. account is its path or UUID; list_accounts
    and describe mark closed ones closed=true. Editing a posted transaction there with
    update_transaction needs no reopening. Reopening posts nothing: the
    entry that brought the balance to zero stays, the holdings count in net
    worth again from the day it closed, and its bank feed stays disconnected
    until it is mapped again (map_feed_accounts). Tell the person you
    reopened it: closing it again is theirs to do, in the app (Account
    options); only dispose_asset closes an account from here, a hand-valued
    asset that is sold or written off. Refused for an open account and for a category. Audited, like
    the REST POST /accounts/{id}/reopen it shares a service path with."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service

        target = ledger_service.resolve_account(session, account)
        # No kick for the net-worth rows this marks stale, as for every MCP
        # write: a read computes them live until the nightly pass stores them.
        reopened = ledger_service.reopen_account(
            session, account_id=target.id, token=_token_row(session, _principal())
        )
        return {
            "id": str(reopened.id),
            "path": reopened.path,
            "name": reopened.name,
            "type": reopened.type,
            "closed": reopened.closed_at is not None,
        }

    return await _run(op)


def _included_ids(ids: list[str] | None) -> list[uuid.UUID] | None:
    return None if ids is None else [uuid.UUID(i) for i in ids]


def _reconcile_question(session: Session, kwargs: dict[str, Any]) -> str | None:
    """The question before a reconcile that would post (#722): asked only
    when the dry run finds a difference to post."""
    from purser import ledger as ledger_service
    from purser import reconciliation as service

    consistent_read(session)
    account = ledger_service.resolve_account(session, kwargs["account"])
    outcome = service.reconcile(
        session,
        account_id=account.id,
        as_of=date_type.fromisoformat(kwargs["as_of"]),
        statement_balance=Decimal(kwargs["statement_balance"]),
        component=kwargs.get("component", "balance"),
        basis=kwargs.get("basis", "posted"),
        included_ids=_included_ids(kwargs.get("included_ids")),
        dry_run=True,
        token=_token_row(session, _principal()),
    )
    if outcome.adjustment == 0:
        return None  # already in balance (a repeat included): nothing is posted
    name = asking.label(account.name, account.path)
    on = outcome.as_of.isoformat()
    change = asking.money(outcome.adjustment, account.currency, signed=True)
    if account.type in ("property", "loan"):
        value = asking.money(outcome.statement_balance, account.currency)
        what = "balance" if account.type == "loan" else "value"
        return (
            f"Set the {what} of {name} to {value} on {on}? Purser posts a change of "
            f"{change} against equity.revaluation."
        )
    figure = asking.money(outcome.statement_balance, account.currency)
    return (
        f"Reconcile {name} to the statement balance of {figure} on {on}? Purser posts a "
        f"reconciliation adjustment of {change}, which needs review until it is explained "
        "or accepted."
    )


@audited_tool(
    kind="write",
    entity="account",
    scope="write",
    emits=NOTHING,
    ask=asking.Ask(
        what="post a reconciliation adjustment",
        question=_reconcile_question,
        where="through Purser's REST API (POST /accounts/{id}/reconcile), or for a hand-valued "
        "asset or a loan on its page in Purser (Record value, Record balance)",
    ),
)
async def reconcile_account(
    account: str,
    as_of: str,
    statement_balance: str,
    basis: str = "posted",
    dry_run: bool = False,
    component: Literal["balance", "cash"] = "balance",
    note: str | None = None,
    included_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Reconcile a checking, savings, cash or credit-card account to a statement,
    or set a hand-valued asset's value or a loan's balance on a date (write
    scope). statement_balance is the figure AS THE STATEMENT SHOWS IT: positive
    = money in the account, or for a credit card or a loan the amount owed.
    Every other amount in the answer is ledger sign (negative when owed). as_of
    is YYYY-MM-DD, today or earlier.

    Unless dry_run=true, Purser posts any difference on as_of for review
    and marks posted rows through as_of cleared if no bank transaction backs
    them. Adjustments affect later dates. Reconcile oldest first.

    included_ids (transaction ids) chooses instead which not cleared rows the
    figure includes: only those are marked; [] includes none. basis is posted
    (default) or pending_inclusive (posted plus pending). On a loan or property,
    both bases count the whole register.

    On a manual brokerage account component="cash" is REQUIRED and the figure is
    cash only, excluding securities and unvested awards. To undo a reconcile,
    void its adjustment (void_transaction); for a property or a loan,
    reverse_value_change.

    Details:

    The adjustment goes to a system category and needs review until it is
    recategorized or split to what it was, or accepted
    (accept_reconciliation_adjustment). When the register already matches
    nothing is posted and the reconcile is still recorded. Any date, any number
    of times: the same date again posts whatever difference remains, so a repeat
    of the same figure posts nothing (adjustment 0, no adjustment_tx_id) but is
    recorded and announced again. balance_today in the answer is today's balance
    in the basis, with the entry. A cash reconcile never changes holdings or
    prices. Other accounts use the default component="balance". Results identify
    which component was reconciled; list_accounts gives last_reconciled_on.
    rows_cleared is how many rows were marked cleared (a dry run counts them);
    mark_cleared with cleared=false takes one mark away. On a checking, savings,
    cash or credit-card account with no bank feed, the figure is compared with
    the whole balance whatever basis says, and pending rows are marked too.
    included_ids takes ids of the rows search_transactions lists for the account
    with status ["unmatched", "pending"], dated on or before as_of, without
    those whose clearing_status is cleared. With no bank feed that is every
    transaction nobody has marked cleared, and the rows a file left uncleared,
    which are posted. A loan, a property or an investment account has none. The
    figure is then compared with the account's cleared balance plus those, basis
    changes nothing, and only those are marked cleared; one the bank lists as
    pending counts but is not marked. [] includes none. The answer adds
    cleared_balance (before them), included_total and included_count; use
    dry_run=true to try a choice until adjustment is 0. A manual transaction
    marked this way still waits for its bank transaction and matches it. A
    hand-valued asset (type property: a house, a car) reconciles to its value:
    statement_balance is what it is worth on as_of, and the difference posts
    against the system account equity.revaluation as a change in value (category
    in the answer), so net worth moves and spending does not. note says where
    the figure came from (an appraisal, an estimate) and is kept on the entry
    beside the figure. A loan reconciles the same way to the balance its lender
    states (owed positive, as the statement prints it)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser import reconciliation as service

        if dry_run:
            consistent_read(session)
        principal = _principal()
        try:
            figure = Decimal(statement_balance)
        except InvalidOperation as exc:
            raise ValueError("statement_balance must be a decimal string") from exc
        outcome = service.reconcile(
            session,
            account_id=ledger_service.resolve_account(session, account).id,
            as_of=date_type.fromisoformat(as_of),
            statement_balance=figure,
            component=component,
            basis=basis,
            included_ids=_included_ids(included_ids),
            dry_run=dry_run,
            token=_token_row(session, principal),
            note=note,
        )
        return {
            "reconciliation_id": (
                str(outcome.reconciliation_id) if outcome.reconciliation_id else None
            ),
            "account_id": str(outcome.account_id),
            "as_of": outcome.as_of.isoformat(),
            "basis": outcome.basis,
            "component": outcome.component,
            "statement_balance": _amount(outcome.statement_balance),
            "target_balance": _amount(outcome.target_balance),
            "ledger_balance": _amount(outcome.ledger_balance),
            "adjustment": _amount(outcome.adjustment),
            "adjustment_tx_id": (
                str(outcome.adjustment_tx_id) if outcome.adjustment_tx_id else None
            ),
            "category": outcome.category_path,
            "balance_today": _amount(outcome.balance_today),
            "last_reconciled_on": outcome.last_reconciled_on.isoformat(),
            "rows_cleared": len(outcome.cleared),
            **(
                {}
                if outcome.included is None
                else {
                    "cleared_balance": _amount(outcome.included.cleared_balance),
                    "included_total": _amount(outcome.included.total),
                    "included_count": len(outcome.included.items),
                }
            ),
            "dry_run": outcome.dry_run,
        }

    return await _run(op)


def _starting_balance_question(session: Session, kwargs: dict[str, Any]) -> str | None:
    """The question before setting or removing a starting balance (#722),
    from a dry run; nothing to ask when it would leave the account as it is."""
    from purser import ledger as ledger_service
    from purser import starting_balance as service

    account = ledger_service.resolve_account(session, kwargs["account"])
    name = asking.label(account.name, account.path)
    if kwargs.get("remove", False):
        row = service.get(session, account.id)
        outcome = service.remove(
            session,
            account_id=account.id,
            actor_token_id=_principal().token_id,
            dry_run=True,
        )
        if outcome.status != "removed" or row is None:
            return None
        amount = asking.money(Decimal(row.amount), account.currency)
        return (
            f"Remove the starting balance of {name}? Purser reverses its entry of {amount} "
            "and stops keeping it in step with the bank."
        )
    if kwargs.get("reset", False) and service.get(session, account.id) is not None:
        outcome = service.reset_from_bank(
            session, account_id=account.id, actor_token_id=_principal().token_id, dry_run=True
        )
        amount = asking.money(outcome.amount, account.currency)
        return (
            f"Set the starting balance of {name} again from the bank? Purser counts the ledger "
            f"as it is now; the starting balance will be {amount}."
        )
    outcome = service.set_from_bank(
        session, account_id=account.id, actor_token_id=_principal().token_id, dry_run=True
    )
    if outcome.status != "set":
        return None  # it already has one
    amount = asking.money(outcome.amount, account.currency)
    dated = f", dated {outcome.entry_date.isoformat()}" if outcome.entry_date else ""
    return (
        f"Set the starting balance of {name} from the bank? Purser posts {amount} against "
        f"Starting balances (equity.opening_balances){dated}."
    )


@audited_tool(
    kind="write",
    entity="account",
    scope="write",
    emits=NOTHING,
    ask=asking.Ask(
        what="set or remove a starting balance",
        question=_starting_balance_question,
        where="through the REST API (POST or DELETE /accounts/{id}/starting-balance)",
    ),
)
async def set_starting_balance(
    account: str,
    remove: bool = False,
    dry_run: bool = False,
    reset: bool = False,
) -> dict[str, Any]:
    """Start a bank-fed checking, savings, cash or credit-card account from the
    balance its bank reported in the latest sync (write scope). Use it to set or
    verify an account's starting balance: the feed usually only brings about
    three months of its transactions.

    You pass only the account, never a figure. Purser takes the bank's figure,
    date, sign and basis, and posts ONE entry for the difference against the
    system account equity.opening_balances (neither income nor spending), dated
    the day before the account's earliest transaction. Safe to repeat: status is
    set (this call), unchanged (it already had one), removed or none. Verify
    setup from that status, not from account_balance, which can differ when
    there are bank pendings or future postings.

    remove=true takes the starting balance out again. reset=true sets an
    existing one again in place, counting the ledger as it is now: what a
    void_transaction refusal ("cannot tell what the starting balance counted")
    asks for on a bank or card account. dry_run=true answers the same without
    writing. It is refused, with the reason, when the bank's balance cannot be
    used.

    Details:

    The starting entry gives way by the amount of older history imported.
    Mapping a new account in the Purser UI does this by default. Amounts are
    ledger sign (a card is negative when owed). A bank's balance cannot be used
    when there is none, or it is stale, in another currency or not for this
    account type. On a brokerage account a void_transaction refusal asks for
    remove=true instead."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser import starting_balance as service

        principal = _principal()
        account_id = ledger_service.resolve_account(session, account).id
        if remove and reset:
            raise ValueError("pass remove or reset, not both")
        if remove:
            outcome = service.remove(
                session,
                account_id=account_id,
                actor_token_id=principal.token_id,
                dry_run=dry_run,
            )
        else:
            call = service.reset_from_bank if reset else service.set_from_bank
            outcome = call(
                session,
                account_id=account_id,
                actor_token_id=principal.token_id,
                dry_run=dry_run,
            )
        return {
            "account_id": str(outcome.account.id),
            "account": outcome.account.path,
            "status": outcome.status,
            "amount": _amount(outcome.amount),
            "entry_date": outcome.entry_date.isoformat() if outcome.entry_date else None,
            "basis": outcome.basis,
            "bank_balance": _amount(outcome.reported) if outcome.reported is not None else None,
            "bank_balance_date": (
                outcome.balance_date.isoformat() if outcome.balance_date else None
            ),
            "transaction_id": str(outcome.transaction_id) if outcome.transaction_id else None,
            "dry_run": outcome.dry_run,
        }

    return await _run(op)


# Plaid ships switched off (#1030): no provider named below; restore the
# Plaid wording (git history) when Plaid is released.
@audited_tool(kind="write", entity="connection", scope="write", emits=NOTHING)
async def map_feed_accounts(
    accounts: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Map the accounts the bank feed delivers onto ledger accounts (write scope).
    Nothing from a delivered account is imported until it is mapped; feed_status
    lists the ones waiting as not_connected.

    Call it with no arguments first: it answers the plan, one line per waiting
    account (ref and the proposed name, type and path), and writes nothing. Show
    the person the plan and get their yes before applying it: AN ACCOUNT'S TYPE
    CANNOT BE CHANGED AFTER MAPPING. A line with confident=false needs the
    person's answer.

    Then call it with accounts=[{"ref": ...}, ...], one line per account to act
    on. A line with only ref takes the proposal. Override any of name, type
    (checking, savings, credit_card, cash, brokerage, loan, property), path,
    starting_balance or investment_kind. To map onto an account Purser already
    has instead of a new one, give account (its path or id). action="ignore"
    leaves the account out of Purser. The whole batch lands or none of it;
    dry_run=true answers the same without writing.

    To stop future imports and keep the register, use disconnect_bank_feed.

    Details:

    Purser's proposal also says whether to start from the bank's balance.
    type_basis says what the type rests on: provider (the feed stated it), name
    (the bank's own words), holdings (the name says nothing and the feed lists
    holdings), balance (a debt, with or without credit left) or default (nothing
    says; offered as checking). The note of a line with confident=false says so
    when the bank names a cash product but also lists holdings in it (ask
    whether it is an investment account, which is type brokerage). A brokerage
    line also carries investment_kind, from the same words of the bank's name
    (ira, roth, 401k/403b; otherwise brokerage). A line with action=ignore is
    the same account arriving through a second login at the same bank
    (duplicate_of names the first); action=blocked cannot be mapped yet.
    investment_kind is for a new brokerage account (brokerage, stock_plan,
    traditional_ira, roth_ira, 401k, roth_401k, hsa, 529, other). account names
    an existing open account (refused, naming its feed, when that account
    already takes a feed: replacing one, replace_feed=true, needs an admin
    token, so ask the person to do it in Purser). A line onto an existing
    account that already has rows imports only rows dated from the day after its
    last posted row, or its own later feed start (feed_start, answered on the
    line), so a bank account that returns under a new id is not counted twice;
    give feed_start (YYYY-MM-DD) to choose another day, or
    use_available_history=true to clear the cutoff. Before applying, Purser
    verifies each selected bank account against a current provider response.
    Mapping imports what was already fetched, and starting_balance (the default
    for a new checking, savings, cash or credit-card account) makes the account
    match the bank at once. The bank's account ids and balances are never shown."""

    def op(session: Session) -> dict[str, Any]:
        from purser.feed import proposals

        principal = _principal()
        if accounts is None:
            return {"plan": [p.as_dict() for p in proposals.plan(session)]}
        replacing = any(isinstance(a, dict) and a.get("replace_feed") for a in accounts)
        if replacing and security.is_admin(list(principal.scopes)) and not principal.may_administer:
            raise McpAuthError(BROWSER_ONLY)
        results = proposals.apply(
            session,
            items=accounts,
            actor_token_id=principal.token_id,
            dry_run=dry_run,
            may_replace=_acts_as_admin(principal),
        )
        return {"results": results, "dry_run": dry_run}

    return await _run(op)


@audited_tool(kind="write", entity="account", scope="admin", emits=NOTHING)
async def disconnect_bank_feed(account: str, confirm: bool = False) -> dict[str, Any]:
    """Disconnect the feed of one open account (ledger path or UUID), keeping
    its register, balances and other bank links. Show the account and ask the
    person before sending confirm=true. This stops future imports."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger
        from purser.feed import service

        if not confirm:
            raise ValueError("Confirm Disconnect this account first")
        target = ledger.resolve_account(session, account)
        service.disconnect_account(session, target.id, actor_token_id=_principal().token_id)
        return {"account": target.path, "state": "manual"}

    return await _run(op)


@audited_tool(kind="write", entity="connection", scope="write", emits=NOTHING)
async def trigger_sync(
    connection_id: str | None = None, account: str | None = None
) -> dict[str, Any]:
    """Fetch from the bank feed now (archive-first, then import); bills and
    transfers are matched and rows categorized shortly after the answer.
    account (path or id) syncs the connection that feeds it, with every
    account on it. Omit both to sync every active connection."""

    from contextlib import ExitStack

    from purser.feed import service as feed_service
    from purser.feed.sync_window import through_matching

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service

        principal = _principal()
        if account is not None:
            if connection_id is not None:
                raise ValueError("pass connection_id or account, not both")
            target = ledger_service.resolve_account(session, account)
            if target.connection_id is None:
                raise ValueError(f"{target.path} has no bank connection; nothing to sync")
            ids = [target.connection_id]
        elif connection_id is not None:
            ids = [uuid.UUID(connection_id)]
        else:
            ids = feed_service.live_connection_ids(session)
        window.enter_context(through_matching())
        results = []
        for outcome in feed_service.sync_connections(
            session, ids, actor_token_id=principal.token_id
        ):
            cid = str(outcome.connection_id)
            if outcome.result is None:
                results.append({"connection_id": cid, "ok": False, "error": outcome.message})
                continue
            line: dict[str, Any] = {
                "connection_id": cid,
                "imported": outcome.result["imported"],
                "ok": True,
            }
            repair = outcome.result.get("gap_repair")
            if repair:  # accounts back from an outage (#481)
                line["gap_repair"] = {
                    k: repair.get(k)
                    for k in ("accounts", "imported", "deferred", "unreachable_before")
                }
            results.append(line)
        return {"synced": results}

    # Matching and categorization run off the request thread. The matching
    # window closes once matching finishes, before categorization starts.
    with ExitStack() as window:
        answer = await _run(op)
        feed_service.start_after_sync(window.pop_all())
    return answer


@audited_tool(kind="write", entity="connection", scope="write", emits=NOTHING)
async def refetch_feed(
    start: str,
    end: str | None = None,
    accounts: list[str] | None = None,
    connection_id: str | None = None,
) -> dict[str, Any]:
    """Re-fetch a date range from SimpleFIN and import what the ledger is
    missing — for a gap a bank outage left (a bank that stopped updating,
    then came back) that the automatic repair after a sync did not cover.
    start/end are ISO dates (end inclusive, default today; at most 90 days
    apart, and the bank serves about 90 days of history). accounts: ledger
    account paths (default every mapped account). connection_id may be
    omitted when there is one connection. Idempotent: rows already in the
    ledger are skipped. Uses one of the day's 24 fetches."""

    from contextlib import ExitStack

    from purser.feed import service as feed_service
    from purser.feed.sync_window import through_matching

    def op(session: Session) -> dict[str, Any]:
        from purser.models import Connection

        principal = _principal()
        if connection_id is not None:
            cid = uuid.UUID(connection_id)
        else:
            ids = list(
                session.execute(
                    select(Connection.id).where(Connection.status != "disabled")
                ).scalars()
            )
            if len(ids) != 1:
                raise ValueError("several connections: pass connection_id")
            cid = ids[0]
        window.enter_context(through_matching())
        result = feed_service.refetch_connection(
            session,
            connection_id=cid,
            start=date_type.fromisoformat(start),
            end=date_type.fromisoformat(end) if end else None,
            accounts=accounts,
            actor_token_id=principal.token_id,
        )
        return {
            "start": result["start"].isoformat(),
            "end": result["end"].isoformat(),
            "accounts": result["accounts"],
            "imported": result["imported"],
            "skipped": result["skipped"],
        }

    with ExitStack() as window:
        answer = await _run(op)
        if answer["imported"]:
            feed_service.start_after_sync(window.pop_all())
    return answer
