"""Tag tools (#1728, DESIGN §10.10): the list, a new tag, and putting tags on
transactions. An agent sees a tag as it sees a category: names and
descriptions as they are, whatever a token withholds.

Registered on import by ``purser.mcp.server``, like the other tool groups.
"""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from purser import tags, transaction_identity
from purser.ledger import LedgerError, NotFoundError
from purser.mcp._registry import _principal, _run, _token_row, audited_tool
from purser.models import Tag
from purser.privacy import NOTHING

MAX_TAGGED = 500


def _tag_out(tag: Tag) -> dict[str, Any]:
    return {
        "name": tag.name,
        **({"description": tag.description} if tag.description else {}),
        "color": tag.color,
    }


@audited_tool(kind="read", entity="tag", scope="read", emits=NOTHING)
async def list_tags() -> list[dict[str, Any]]:
    """Every tag: name, description (when it has one), color and how many
    transactions carry it, the most used first, with how many scheduled
    transactions (schedules) and rules add it when any do. A tag is a label for
    something no category can say, such as a trip, a property or what is to
    be reimbursed; a transaction has one category and any number of tags.
    Voided transactions and scheduled ones that have not happened are not
    counted. What a tag adds up to is spending_summary(tag=...), and the tags
    side by side spending_summary(group_by='tag')."""

    def op(session: Session) -> list[dict[str, Any]]:
        return [
            {
                **_tag_out(tag),
                "transactions": on.transactions,
                **({"schedules": on.schedules} if on.schedules else {}),
                **({"rules": on.rules} if on.rules else {}),
            }
            for tag, on in tags.listed(session)
        ]

    return await _run(op)


@audited_tool(kind="write", entity="tag", scope="write", emits=NOTHING)
async def create_tag(
    name: str, description: str | None = None, color: str | None = None
) -> dict[str, Any]:
    """Create a tag (write scope). The only call that makes one: every other
    refuses a name no tag has, naming the nearest. Read list_tags first, and
    create one only when the person wants a tag that is not there. description
    says what belongs under it. color is grey, blue, teal, green, olive,
    amber, rust or pink; left out, the next one. A name another tag has, in
    any case, is refused."""

    def op(session: Session) -> dict[str, Any]:
        tag = tags.create(
            session,
            name=name,
            color=color,
            description=description,
            token_id=_token_row(session, _principal()).id,
        )
        return _tag_out(tag)

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def set_tags(
    transaction_ids: list[str], add: list[str] | None = None, remove: list[str] | None = None
) -> dict[str, Any]:
    """Put tags on transactions, or take them off (write scope; 1 to 500 ids
    a call, whole or not at all). add and remove are names from list_tags, in
    any case; the transactions keep their other tags. A name no tag has is
    refused with the nearest ones: use the one the person meant, or ask, and
    create_tag only for a tag they want new. add goes on the transaction
    itself and so covers every line of a split; to tag one line, use
    split_transaction. remove also takes the tag off a split's lines. Any
    status, posted included: tags are annotations, so no correction is
    written, and they stay with the transaction through corrections and the
    bank's posted copy of a pending one. changed counts the transactions
    whose tags changed, each with its own history entry; a repeat changes
    nothing. not_live lists ids skipped because the transaction was voided
    while pending. For what is still to come, tag the schedule
    (update_schedule) or write a rule (propose_rule)."""

    def op(session: Session) -> dict[str, Any]:
        if not transaction_ids:
            raise LedgerError("name at least one transaction to tag")
        if len(transaction_ids) > MAX_TAGGED:
            raise LedgerError(
                f"at most {MAX_TAGGED} transactions a call; this call names {len(transaction_ids)}"
            )
        if not add and not remove:
            raise LedgerError("give add or remove: the tags to put on or take off")
        supplied = {ref: uuid.UUID(ref) for ref in transaction_ids}
        exact = transaction_identity.resolve_many(session, set(supplied.values()))
        for ref, tx_id in supplied.items():
            if tx_id not in exact:
                raise NotFoundError(f"transaction {ref} not found")
        putting = tags.resolve(session, add or [])
        taking = tags.resolve(session, remove or [])
        rows = set(exact.values())
        live = tags.taggable(session, rows)
        changed = tags.change_many(
            session,
            live,
            add=putting,
            remove=taking,
            token_id=_token_row(session, _principal()).id,
        )
        passed = [ref for ref, tx_id in supplied.items() if exact[tx_id] not in live]
        return {
            "transactions": len(live),
            "changed": changed,
            **({"added": [t.name for t in putting]} if putting else {}),
            **({"removed": [t.name for t in taking]} if taking else {}),
            **({"not_live": passed} if passed else {}),
        }

    return await _run(op)
