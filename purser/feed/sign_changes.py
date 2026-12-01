"""A bank that changes its sign convention partway through an account's history
(issue #638 phase 1, DESIGN §7.1, decision 165).

**The guard.** On a hash miss the importer asks whether the same bank line,
with the opposite raw amount, is a row the ledger already holds: the mirror
identity is computed with the provider's identity recipe (``importer.
_mirror_hashes``, #688: account, date, negated raw amount, description and
occurrence ordinal), so a pair is an exact identity comparison, never a fuzzy match
(decision 40). It is a re-sent line with its sign flipped when the account
holds that identity from an EARLIER fetch and this payload does not list it
under its own identity. A same-day purchase and refund of one amount at one
merchant is not caught: the payload still lists the purchase. Two opposite
rows that arrive in one payload are not caught either: neither came from an
earlier fetch.

- A **posted** original stands: the incoming copy is skipped
  (``skipped_sign_changed``). Posted rows are immutable, so the identity
  cannot move onto it; a copy the bank keeps re-sending is skipped on every
  fetch, as decision 74's re-described rows are.
- An **open pending** original: the row imports as before. Skipping it would
  let the vanished-pending sweep void the only copy.

Both count in ``sign_changed`` and are listed in the import's
``sign_changes``. The guard reads only the ledger and the payload, so it
gives the same answer on every import path, replay included.

**Telling the person** (``notify``): once per original, never again for the
same original. An episode is one open ``sign_change`` suggestion per account
(level Problems on Needs attention, decision 154); its evidence remembers the
identities of the originals it reported, which survive a purge and replay.
New originals while the card is open join it; once someone acknowledges it
(accepted or rejected), only an original no card has reported opens a new
episode. Each call emits ``feed.sign_changed`` per account with the new
originals summed. No institution knowledge anywhere: identities only.
"""

import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import events
from purser.core import ledger as core
from purser.models import Account, Posting, RawFetch, Transaction

EVENT = "feed.sign_changed"
SKIPPED = "skipped"
IMPORTED = "imported"
# The pairs an event payload carries; the card keeps more (its own cap).
EVENT_PAIRS_CAP = 10


@dataclass(frozen=True)
class Mirrored:
    """The ledger row an incoming row mirrors: ``bank_row_id`` holds the
    mirror identity (the import row the bank line first landed as),
    ``original_id`` is where that bank line stands now (the row itself, or
    the transfer, split or correction its lineage leads to), the row a person
    opens."""

    original_id: uuid.UUID
    bank_row_id: uuid.UUID
    posted: bool
    # The bank line is one a person voided (decision 174, ``voids``): the copy
    # is skipped like a posted original's, and the record says so.
    voided: bool = False

    # A voided pending's flipped copy imports (decision 174): set False.
    skip_voided: bool = True

    @property
    def skip(self) -> bool:
        """The incoming copy is skipped: the original stands (posted), or the
        posted line was voided and the copy would bring back what the person
        took out of the books."""
        return self.posted or (self.voided and self.skip_voided)

    def record(
        self, account: Account, raw_fetch: RawFetch, on: date, raw: Decimal
    ) -> dict[str, str]:
        """One entry of the import's ``sign_changes`` (and of the sync's audit
        row): the account, the line's date, what the bank sent before (``was``)
        and now (``now``, both raw, before ``feed_invert``), the original and
        the import row holding its identity, and whether the incoming row was
        skipped or imported."""
        return {
            "account_id": str(account.id),
            "date": on.isoformat(),
            "original_id": str(self.original_id),
            "bank_row_id": str(self.bank_row_id),
            "outcome": SKIPPED if self.skip else IMPORTED,
            "was": str(core.quantize(-raw)),
            "now": str(core.quantize(raw)),
            "raw_fetch_id": str(raw_fetch.id),
            **({"voided": "true"} if self.voided else {}),
        }


def _real_legs(session: Session, tx_id: uuid.UUID) -> int:
    return int(
        session.execute(
            select(func.count(Posting.id))
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == tx_id, Account.is_virtual.is_(False))
        ).scalar_one()
    )


def mirrored_original(
    session: Session,
    raw_fetch: RawFetch,
    account: Account,
    *,
    mirror_hash: str,
    listed: frozenset[str],
) -> Mirrored | None:
    """Where the bank line the incoming row mirrors stands in the ledger, or
    None (import as before).

    The mirror identity must be held by an import row on ``account`` from an
    earlier fetch, and this payload must not list it under its own identity.
    That is the whole of "the bank no longer lists the original": the
    identity includes the date, so the original is dated the incoming row's
    own date, which the payload covers (the bridge returns rows inside the
    requested window, whose bounds are whole UTC days, and posted rows are
    dated by their UTC date, as decision 74 relies on). So the original's
    absence from a payload that carries its mirror is the evidence. No
    window is checked: an archived fetch re-imported (map, replay) has none,
    and a check only the live import could make would let a purge and replay
    give another ledger; a bridge that sends rows outside its window is far
    likelier to be re-sending an old row than delivering a same-day refund
    under the same description.

    The holder stands for money still in the ledger when it is:

    - posted (corrected or not: the identity stays on the original);
    - an open pending (the copy then imports: the sweep could void the only
      copy);
    - void and merged on: auto-linked or absorbed into a transfer, merged by
      a confirmed pair, merged into a split as backing. Its lineage is walked
      to its head (through further merges and corrections,
      ``schedules.chain_heads``): a posted head stands like a posted
      original, a pending head like an open pending, a void head for
      nothing.

    It stands for nothing when it is void and superseded by a one-sided row
    (a pending the bank posted under another identity: its identity left the
    payload because the bank changed the line, not its sign) or void with no
    successor (a vanished pending, a pending the feed voided).

    A posted line a person or an agent voided (``voids.voided_ids``: the
    original behind its zero row) is skipped: the copy would bring back what
    the person took out of the books. A voided pending never holds back its
    posted form (decision 174): its flipped copy imports, as an open
    pending's does. Either record carries ``voided``."""
    if mirror_hash in listed:
        return None  # the bank still sends the original: a genuine opposite row
    holder = session.execute(
        select(Transaction.id, Transaction.status, Transaction.superseded_by)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.content_hash == mirror_hash,
            Posting.account_id == account.id,
            Transaction.origin == core.Origin.IMPORT.value,
            Transaction.source_fetch_id.is_not(None),
            Transaction.source_fetch_id != raw_fetch.id,
        )
        .limit(1)
    ).one_or_none()
    if holder is None:
        return None
    # A line a person voided (decision 174) — its posted original behind a
    # zero row, or a voided pending — is asked through THE predicate: the
    # copy is that same line, so it is skipped, counted and reported as
    # mirroring a voided row, never landed as new money. The line stands now
    # in its zero row (a pending's void row itself), the row a person opens.
    from purser import lineage, voids

    if voids.voided_ids(session, [holder.id]):
        if holder.status == core.Status.VOID.value:
            # A voided pending never holds back its posted form (decision
            # 167): its flipped posted copy imports, as an open pending's
            # does, and is reported as mirroring a voided row.
            return Mirrored(holder.id, holder.id, posted=False, voided=True, skip_voided=False)
        stands = lineage.current_rows(session, [holder.id])[holder.id]
        return Mirrored(stands, holder.id, posted=False, voided=True)
    if holder.status == core.Status.POSTED.value:
        return Mirrored(holder.id, holder.id, posted=True)
    if holder.status == core.Status.PENDING.value:
        return Mirrored(holder.id, holder.id, posted=False)
    if holder.superseded_by is None or _real_legs(session, holder.superseded_by) < 2:
        return None  # a vanished pending, a person's void, or a re-identified posting
    # Function-local: schedules is a service module the feed layer does not
    # load at import time (its walk also follows a merged row into its merge).
    from purser.schedules import chain_heads

    head_id = chain_heads(session, [holder.id])[holder.id]
    head_status = session.execute(
        select(Transaction.status).where(Transaction.id == head_id)
    ).scalar_one()
    if head_status == core.Status.POSTED.value:
        return Mirrored(head_id, holder.id, posted=True)
    if head_status == core.Status.PENDING.value:
        return Mirrored(head_id, holder.id, posted=False)
    return None  # the whole line was voided since: nothing of it stands


def notify(session: Session, records: list[dict[str, str]]) -> None:
    """Tell the person about the originals in ``records`` that no
    ``sign_change`` card has reported yet: per account, one
    ``feed.sign_changed`` event and the episode's card (opened, or the open
    one extended). An original already reported says nothing again. The
    caller holds the accounts' locks (the import's), so two imports of one
    account do not interleave here."""
    from purser import suggestions

    by_account: OrderedDict[str, list[dict[str, str]]] = OrderedDict()
    for record in records:
        by_account.setdefault(record["account_id"], []).append(record)
    for account_id, rows in by_account.items():
        account = session.get(Account, uuid.UUID(account_id))
        if account is None:  # pragma: no cover - the import just wrote to it
            continue
        # Keyed by the import row holding the identity: two bank lines merged
        # into one transfer are two originals with one place to open.
        firsts: OrderedDict[uuid.UUID, dict[str, str]] = OrderedDict()
        for row in rows:
            firsts.setdefault(uuid.UUID(row["bank_row_id"]), row)
        originals: dict[uuid.UUID, str | None] = {
            row.id: row.content_hash
            for row in session.execute(
                select(Transaction.id, Transaction.content_hash).where(
                    Transaction.id.in_(list(firsts))
                )
            )
        }
        reported = suggestions.sign_change_reported(session, account.id)
        new: list[dict[str, Any]] = []
        hashes: list[str] = []
        for bank_row_id, row in firsts.items():
            tx_hash = originals.get(bank_row_id)
            if tx_hash is None or tx_hash in reported:
                continue
            reported.add(tx_hash)
            hashes.append(tx_hash)
            new.append(
                {
                    "date": row["date"],
                    "was": row["was"],
                    "now": row["now"],
                    "original_id": row["original_id"],
                    "outcome": row["outcome"],
                    **({"voided": True} if row.get("voided") else {}),
                }
            )
        if not new:
            continue
        new.sort(key=lambda pair: (pair["date"], pair["original_id"]))
        card = suggestions.record_sign_change(
            session, account=account, pairs=new, original_hashes=hashes
        )
        skipped = sum(1 for pair in new if pair["outcome"] == SKIPPED)
        events.emit(
            session,
            type_=EVENT,
            entity_type="account",
            entity_id=account.id,
            payload={
                "account_id": str(account.id),
                "account": account.path,
                "count": len(new),
                "skipped": skipped,
                "imported": len(new) - skipped,
                "first_date": new[0]["date"],
                "last_date": new[-1]["date"],
                "feed_invert": bool(account.feed_invert),
                "suggestion_id": str(card.id),
                "raw_fetch_id": rows[-1]["raw_fetch_id"],
                "pairs": new[:EVENT_PAIRS_CAP],
            },
            # An identity no card reported before: unique to this telling.
            dedup_key=f"{account.id}:{min(hashes)}",
        )
    session.flush()
