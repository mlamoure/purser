"""A later bank row backs a split's unbacked ``[Account]`` line (issue #627,
DESIGN §3.3/§5/§6, decision 180; amends 118).

A split (decision 118) may carry an ``[Account]`` line no bank row backs yet:
a paycheck's retirement contribution pointing at a brokerage before that
brokerage's feed delivers the contribution. When the row arrives it is the
other side of the line, Quicken's "match the download to the waiting
entry", so it is **attached**: merged into the split without rewriting it
(``splits.attach_rows``) — never counted beside it.

Who may back what:

- a line of a live split head a person or an agent made, dated within the
  last ``LINE_WINDOW_DAYS`` (30), with that line still unbacked
  (``open_lines``);
- a row that could back it explicitly (``splits._check_backer``: live, one
  bank line, one account leg and one category, no system leg, not a
  transfer or a split, and ``splits.backer_refusals``: no live match on any
  row of its correction chain, an attach the account's starting balance can
  follow), on the line's account, with a nonzero
  leg, dated within ``BACKING_WINDOW_DAYS`` (7) of the split
  (``eligible_rows``); one row backs the line when its leg equals the
  line's leg **exactly**. Partial amounts never back a line.

``attach_arrivals`` — in ``import_fetch`` after the per-account imports and
the pending reconciliation, before the transfer pass and the true-up, and
first in the daily job — attaches a row automatically only when it is the
one exact row for the line, the line is the only unbacked line it is exact
for, the transfer planner finds no counterpart for it (``_transfer_claims``)
and no rejected card names that line and row. The attach is recorded as a
``split_backing`` card written already accepted (source ``automatic``), so a
detach is remembered and the attach is listed under Done for you
(``list_attached_automatically``) with Undo (``undo_card``).

``sync_cards`` — after the transfer pass — offers everything else as an open
card: one per (line, exact row) when there are several, when the row is
exact for several lines or when it is also a transfer candidate; and, for a
line with no exact row, one for the whole set of a day's rows from one
fetch that sums exactly (feeds that send one row per fund). No subset is
searched. A card whose line or rows stopped being eligible is withdrawn.

A detach (``splits.detach_rows``: Undo, a re-split that leaves the row out)
marks the card for that line and those rows rejected — created rejected
when none exists — so nothing attaches them again.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, selectinload

from purser import audit, clock, matching, splits, voids
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import suggestions as suggestions_service
from purser.core import ledger as core
from purser.logging import get_logger
from purser.models import Account, ApiToken, Posting, Suggestion, Transaction

log = get_logger(__name__)

KIND = suggestions_service.KIND_SPLIT_BACKING
# Only splits this recent are looked at, the "split like last time" card's
# window: a first pass over a long history never attaches anything old.
LINE_WINDOW_DAYS = splits.CARD_WINDOW_DAYS
# A row is a candidate within this many days either side of the split's
# date, the window the candidates list uses: some feeds date the
# contribution before the pay date.
BACKING_WINDOW_DAYS = splits.BACKING_WINDOW_DAYS
# Done for you lists automatic attaches this recent, as it lists what
# schedules' rules confirmed (#705).
LISTED_DAYS = matching.RULE_CONFIRMED_DAYS
# For this many days after an automatic attach, every sync and daily job asks
# whether the transfer planner would now pair the row; if so it is detached
# and offered as a card (#627 review: a transfer's other side arriving a sync
# later).
RECHECK_DAYS = 7
REASON_TRANSFER_COUNTERPART = "transfer_counterpart"


@dataclass(frozen=True)
class OpenLine:
    """One unbacked ``[Account]`` line of a live split head."""

    head: Transaction
    root: uuid.UUID  # the split's correction root, which a re-split keeps
    ref: splits.LineRef
    account: Account
    split_account: Account
    # Its place among the split's lines: two equal lines on one account are
    # two lines, so a row exact for both is never "the only line" (a card).
    index: int = 0

    @property
    def key(self) -> tuple[uuid.UUID, int]:
        return (self.head.id, self.index)


def _load_heads(session: Session, ids: list[uuid.UUID]) -> list[Transaction]:
    if not ids:
        return []
    return list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id.in_(ids))
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        ).scalars()
    )


def _is_live_head(session: Session, tx: Transaction | None) -> bool:
    return (
        tx is not None
        and tx.split_account_id is not None
        and tx.status in matching.MATCHABLE_STATUSES
        and tx.superseded_by is None
        and not session.execute(
            select(exists().where(Transaction.reverses_id == tx.id))
        ).scalar_one()
    )


def lines_of(session: Session, head: Transaction) -> list[OpenLine]:
    """The unbacked ``[Account]`` lines of split ``head`` (any age, any
    author): what a card's line resolves against."""
    own = splits.own_leg(head)
    if own is None:
        return []
    root = bank_lineage.correction_roots(session, [head.id])[head.id]
    out: list[OpenLine] = []
    for index, line in enumerate(splits.describe_lines(session, head)):
        if line["kind"] != "account" or line.get("backing_ids"):
            continue
        account = ledger_service.resolve_account(session, line["target"][1:-1])
        out.append(
            OpenLine(
                head=head,
                root=root,
                ref=splits.LineRef(line["target"], core.quantize(line["amount"])),
                account=account,
                split_account=own.account,
                index=index,
            )
        )
    return out


def open_lines(session: Session) -> list[OpenLine]:
    """Every unbacked ``[Account]`` line a row may attach to: lines of live
    split heads a person or an agent made (never a QIF import's), dated
    within the last ``LINE_WINDOW_DAYS``."""
    since = clock.ledger_today() - timedelta(days=LINE_WINDOW_DAYS)
    ids = list(
        session.execute(
            select(Transaction.id).where(
                splits._live_split_heads(),
                Transaction.origin.in_(splits.USER_ORIGINS),
                Transaction.date >= since,
            )
        ).scalars()
    )
    return [line for head in _load_heads(session, ids) for line in lines_of(session, head)]


def _leg(row: Transaction) -> Decimal:
    return splits._real_leg_amount(row)


def eligible_rows(session: Session, line: OpenLine) -> list[Transaction]:
    """The rows that could back ``line`` by account and date, whatever their
    amount: live chain heads on the line's account within
    ``BACKING_WINDOW_DAYS`` of the split, each a single bank row
    (``splits._check_backer``'s conditions) with a nonzero leg that
    ``splits.backer_refusals`` lets back the line: its bank line settles
    nothing on any row of its correction chain, and the account's starting
    balance can follow the attach (#627 release review M2, M3). In date
    order. A zero leg (a row voided to nothing) never backs anything."""
    window = timedelta(days=BACKING_WINDOW_DAYS)
    rows = list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                Posting.account_id == line.account.id,
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                Transaction.id != line.head.id,
                Transaction.date >= line.head.date - window,
                Transaction.date <= line.head.date + window,
                bank_lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
            .distinct()
        ).scalars()
    )
    shaped: list[Transaction] = []
    for row in rows:
        real = [p for p in row.postings if not p.account.is_virtual]
        virtual = [p for p in row.postings if p.account.is_virtual]
        if len(real) != 1 or len(virtual) != 1 or real[0].account_id != line.account.id:
            continue
        if ledger_service.has_system_leg(row.postings) or _leg(row) == 0:
            continue
        shaped.append(row)
    refused = splits.backer_refusals(session, shaped, account=line.account, split=line.head)
    shaped = [row for row in shaped if row.id not in refused]
    shaped.sort(key=lambda r: (r.date, r.created_at, r.id))
    return shaped


def _transfer_claims(session: Session) -> set[uuid.UUID]:
    """The rows the transfer planner finds a counterpart for: every row of a
    transfer candidate pair (posted or pending, ``candidate_pairs``) and
    every row the auto-link plan would absorb or merge (a declared pair
    beyond the standard window, an open transfer leg). Such a row gets a
    card, never an automatic attach, so it is never claimed twice."""
    from purser import rules as rules_service
    from purser import transfers  # function-local: transfers imports matching

    claimed = {
        row_id
        for _, outgoing, incoming in transfers.candidate_pairs(session)
        for row_id in (outgoing.id, incoming.id)
    }
    plan = transfers.plan_auto_links(
        session, rules_service.declared_pairs(rules_service.load_active(session))
    )
    claimed |= {a.row.id for a in plan.absorbs}
    claimed |= {row_id for m in plan.merges for row_id in (m.outgoing.id, m.incoming.id)}
    return claimed


def bank_keys(session: Session, row_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """row id -> the bank identity of the line it carries: the content hash
    held along its lineage (the row's own, else the nearest earlier row's;
    the hash moves onto a detached row's clone and stays on a merged row),
    else its lineage root's id. A detach or a rejection is remembered by
    this key, so the memory survives a purge and a replay, which delete the
    rows but bring back the same bank identities (#627 review)."""
    if not row_ids:
        return {}
    ancestry = bank_lineage.ancestry(session, row_ids)
    every = {i for rid in row_ids for i in (rid, *ancestry[rid])}
    hashes = dict(
        session.execute(
            select(Transaction.id, Transaction.content_hash).where(
                Transaction.id.in_(every), Transaction.content_hash.is_not(None)
            )
        ).all()
    )
    out: dict[uuid.UUID, str] = {}
    for rid in row_ids:
        chain = [rid, *ancestry[rid]]
        held = next((hashes[i] for i in chain if i in hashes), None)
        out[rid] = f"h:{held}" if held is not None else f"r:{chain[-1]}"
    return out


def memory_keys(session: Session, row_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    """row id -> every bank identity a rejection of the row may be filed
    under: its own (``bank_keys``) and the content hash of each earlier row
    of its bank line (a pending this posted row replaced under a new
    identity), so "not this one" said of a pending holds once it posts
    (#627 review)."""
    if not row_ids:
        return {}
    own = bank_keys(session, row_ids)
    ancestry = bank_lineage.ancestry(session, row_ids)
    every = {i for rid in row_ids for i in ancestry[rid]}
    hashes = dict(
        session.execute(
            select(Transaction.id, Transaction.content_hash).where(
                Transaction.id.in_(every), Transaction.content_hash.is_not(None)
            )
        ).all()
    )
    out: dict[uuid.UUID, list[str]] = {}
    for rid in row_ids:
        keys = [own[rid]]
        for earlier in ancestry[rid]:
            key = f"h:{hashes[earlier]}" if earlier in hashes else None
            if key is not None and key not in keys:
                keys.append(key)
        out[rid] = keys
    return out


def _rejected_any(session: Session, line: OpenLine, keys: list[str]) -> bool:
    """Whether a rejected card names ``line`` and one row under any of
    ``keys`` (``memory_keys``)."""
    fingerprints = [_fingerprint(line, [key]) for key in keys]
    return (
        session.execute(
            select(Suggestion.id)
            .where(
                Suggestion.fingerprint.in_(fingerprints),
                Suggestion.status == suggestions_service.STATUS_REJECTED,
            )
            .limit(1)
        ).first()
        is not None
    )


def _fingerprint(line: OpenLine, keys: list[str]) -> str:
    return suggestions_service.split_backing_fingerprint(
        line.root, line.account.id, line.ref.amount, keys
    )


def _draft(
    line: OpenLine, rows: list[Transaction], *, automatic: bool
) -> suggestions_service.SplitBackingDraft:
    return suggestions_service.SplitBackingDraft(
        split_transaction_id=line.head.id,
        split_account=str(line.split_account.path),
        split_date=line.head.date,
        payee=line.head.payee.name if line.head.payee else None,
        line_target=line.ref.target,
        line_amount=core.quantize(line.ref.amount),
        account=str(line.account.path),
        rows=[
            suggestions_service.SplitBackingRow(
                id=row.id, date=row.date, amount=_leg(row), status=row.status
            )
            for row in rows
        ],
        automatic=automatic,
    )


def _card(session: Session, fingerprint: str) -> Suggestion | None:
    return session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()


def _lock_card(session: Session, card: Suggestion, *, skip_locked: bool) -> Suggestion | None:
    """``card`` locked (``FOR UPDATE``) and read afresh, so a decision another
    request committed meanwhile is what the caller sees. Taken AFTER the
    split and its rows (``splits`` LOCK ORDER: split, rows, card). An
    automatic pass passes ``skip_locked`` and gets None while a person holds
    the card, so it never waits for one (#627 release review L1)."""
    return session.execute(
        select(Suggestion)
        .where(Suggestion.id == card.id)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _create_card(
    session: Session,
    *,
    line: OpenLine,
    rows: list[Transaction],
    keys: list[str],
    source: str,
    automatic: bool,
    actor_token_id: uuid.UUID | None,
) -> tuple[Suggestion, bool]:
    draft = _draft(line, rows, automatic=automatic)
    return suggestions_service._create_once(
        session,
        kind=KIND,
        draft=draft.stored(),
        source=source,
        fingerprint=_fingerprint(line, keys),
        subject_account_id=line.account.id,
        subject_payee_id=line.head.payee_id,
        counterparty_account_id=line.split_account.id,
        evidence={
            "occurrences": [
                {"date": row.date.isoformat(), "amount": str(_leg(row))} for row in rows
            ]
        },
        confidence=None,
        detector=suggestions_service.SPLIT_BACKING_DETECTOR,
        detector_version=1,
        actor_token_id=actor_token_id,
        event_payload={
            "transaction_id": str(line.head.id),
            "account": str(line.account.path),
            "row_ids": [str(row.id) for row in rows],
        },
    )


def _decide_system(
    session: Session,
    card: Suggestion,
    *,
    status: str,
    actor_token_id: uuid.UUID | None,
    reason: str,
    head: Transaction | None = None,
    source: str | None = None,
) -> None:
    """Close ``card`` as ``status`` on the automatic step's (or a detach's)
    behalf, with its audit row and ``suggestion.decided`` event:
    ``accepted`` records ``head`` as what it produced, and with ``source``
    re-labels the card as the automatic step's record (an open or withdrawn
    card it settled); ``rejected`` may also take back an accepted card — a
    detach undoes an attach."""
    if card.status == status:
        return
    if source is not None:
        card.source = source
        if source == suggestions_service.SOURCE_AUTOMATIC:
            card.draft = {**card.draft, "automatic": True}
    if status == suggestions_service.STATUS_ACCEPTED:
        card.status = suggestions_service.STATUS_OPEN  # a withdrawn card it settles
    session.flush()  # _close_card re-reads the row under its lock
    suggestions_service._close_card(
        session,
        card,
        status=status,
        actor_token_id=actor_token_id,
        reason=reason,
        result=("transaction", head.id) if head is not None else None,
    )


# ---------------------------------------------------------------------------
# The survey: lines, their exact rows, and which rows are exact for which
# ---------------------------------------------------------------------------


@dataclass
class _Survey:
    lines: list[OpenLine]
    eligible: dict[tuple[uuid.UUID, int], list[Transaction]]
    exact: dict[tuple[uuid.UUID, int], list[Transaction]]
    exact_for: dict[uuid.UUID, set[tuple[uuid.UUID, int]]]


def _survey(session: Session, lines: list[OpenLine]) -> _Survey:
    eligible: dict[tuple[uuid.UUID, int], list[Transaction]] = {}
    exact: dict[tuple[uuid.UUID, int], list[Transaction]] = {}
    exact_for: dict[uuid.UUID, set[tuple[uuid.UUID, int]]] = defaultdict(set)
    for line in lines:
        rows = eligible_rows(session, line)
        eligible[line.key] = rows
        exact[line.key] = [row for row in rows if _leg(row) == line.ref.leg]
        for row in exact[line.key]:
            exact_for[row.id].add(line.key)
    return _Survey(lines=lines, eligible=eligible, exact=exact, exact_for=exact_for)


# ---------------------------------------------------------------------------
# The automatic step
# ---------------------------------------------------------------------------


def auto_attach_enabled() -> bool:
    """The household setting ``split_backing_auto_attach`` (decision 180):
    off by default, so every case is a card."""
    from purser import appsettings

    return bool(appsettings.effective().split_backing_auto_attach)


def _nearer_paycheck(session: Session, line: OpenLine, row: Transaction) -> bool:
    """Whether another live, unsplit row from the split's payer (its payee's
    alias group) on the split's own account is at least as near in date to
    ``row`` as the split is: that row is probably the paycheck ``row``
    belongs to (a weekly payroll whose earlier split line is still waiting),
    so the attach is a person's call (#627 review)."""
    head = line.head
    if head.payee_id is None:
        return False
    gap = timedelta(days=abs((row.date - head.date).days))
    return (
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.payee_id.in_(splits._payee_group(session, head.payee_id)),
                Transaction.id != head.id,
                Transaction.id != row.id,
                Transaction.split_account_id.is_(None),
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.date >= row.date - gap,
                Transaction.date <= row.date + gap,
                Posting.account_id == line.split_account.id,
                bank_lineage.chain_head_clause(),
                # A voided duplicate paycheck is no paycheck.
                ~voids.voided_clause(),
            )
            .limit(1)
        ).first()
        is not None
    )


def _would_pair(session: Session, row: Transaction) -> bool:
    """Whether ``row``, merged into a split, would be in a transfer candidate
    pair if it were a standalone bank row again: the candidate list's own
    pairing (``transfers.candidate_pairs`` with the row read into the pool,
    income credits and suppressed pairs ruled out as there), so the re-check
    never detaches a row the attach step would not then treat as a transfer
    candidate."""
    from purser import transfers  # function-local: transfers imports matching

    return any(
        row.id in (outgoing.id, incoming.id)
        for _, outgoing, incoming in transfers.candidate_pairs(session, extra=[row])
    )


def recheck_automatic(session: Session) -> int:
    """For ``RECHECK_DAYS`` after an automatic attach, at every sync and in
    the daily job: when the transfer planner would now pair the merged row
    (its counterpart arrived later), detach it exactly, without remembering
    a rejection, and put its card back in the inbox for the person to decide
    (``transaction.split_backing_removed`` with reason
    ``transfer_counterpart``; ``whats_new.splits_unattached``). Runs whatever
    the setting says, so turning it off never strands such a row. Returns
    how many attaches it took back."""
    since = clock.ledger_now() - timedelta(days=RECHECK_DAYS)
    cards = list(
        session.execute(
            select(Suggestion)
            .where(
                Suggestion.kind == KIND,
                Suggestion.status == suggestions_service.STATUS_ACCEPTED,
                Suggestion.source == suggestions_service.SOURCE_AUTOMATIC,
                Suggestion.decided_at >= since,
            )
            .order_by(Suggestion.decided_at, Suggestion.id)
        ).scalars()
    )
    undone = 0
    for card in cards:
        found = _attached_rows(session, card)
        if found is None:
            continue
        head, rows = found
        if not any(_would_pair(session, row) for row in rows):
            continue
        try:
            # The split first, then its rows (``splits`` LOCK ORDER).
            ledger_service.lock_transaction(session, head.id, skip_locked=True)
            for row in rows:
                ledger_service.lock_transaction(session, row.id, skip_locked=True)
        except (ledger_service.RowBusy, ledger_service.NotFoundError):
            continue  # the next pass looks again
        # Read again under the locks: an undo may have detached the rows
        # (and closed the card) between the read above and the locks. The
        # card last, skipped while a person holds it.
        if _lock_card(session, card, skip_locked=True) is None:
            continue
        again = _attached_rows(session, card) if card.status == "accepted" else None
        if again is None or {r.id for r in again[1]} != {r.id for r in rows}:
            continue
        splits.detach_rows(
            session,
            head=head,
            rows=rows,
            token=None,
            reason=REASON_TRANSFER_COUNTERPART,
            suggestion_id=card.id,
            remember=False,
        )
        before = {"status": card.status, "source": card.source}
        card.status = suggestions_service.STATUS_OPEN
        card.source = suggestions_service.SOURCE_DETECTED
        # Taken back: never attached on its own again, only by the person.
        card.draft = {**card.draft, "automatic": False, "taken_back": True}
        card.decided_at = None
        card.decided_by = None
        card.result_entity_type = None
        card.result_entity_id = None
        card.updated_at = datetime.now(UTC)
        session.flush()
        audit.record(
            session,
            actor_token_id=None,
            action="suggestion.reopen",
            entity_type="suggestion",
            entity_id=card.id,
            before=before,
            after={
                "status": card.status,
                "source": card.source,
                "reason": REASON_TRANSFER_COUNTERPART,
            },
        )
        undone += 1
    if undone:
        log.info("split backing attaches taken back", undone=undone)
    return undone


def attach_arrivals(session: Session) -> int:
    """The automatic step (decision 180). First takes back any recent
    automatic attach whose row the transfer planner would now pair
    (``recheck_automatic``). Then, only when the household setting
    ``split_backing_auto_attach`` is on, attaches each row that is
    unambiguously the other side of an unbacked line: it is POSTED, the one
    exact row for the line, the line is the only unbacked line it is exact
    for, the transfer planner finds no counterpart for it, no other paycheck
    from the split's payer is as near to it as the split, and no rejected
    card names that line and row. Recorded as an accepted ``split_backing``
    card (source ``automatic``). With the setting off it attaches nothing:
    ``sync_cards`` offers every case as a card. A row or split another
    writer holds is left for the next pass; after its locks the step reads
    the line again, so a backing a person made meanwhile wins. Returns how
    many rows it attached. The caller owns the commit."""
    recheck_automatic(session)
    if not auto_attach_enabled():
        return 0
    lines = open_lines(session)
    if not lines:
        return 0
    survey = _survey(session, lines)
    unique: list[tuple[OpenLine, Transaction]] = []
    for line in lines:
        rows = survey.exact[line.key]
        if len(rows) == 1 and survey.exact_for[rows[0].id] == {line.key}:
            unique.append((line, rows[0]))
    # A pending row is never attached on its own: if it posts for another
    # amount the merged pending would stay the backer beside the posted row.
    unique = [(line, row) for line, row in unique if row.status == core.Status.POSTED.value]
    unique = [(line, row) for line, row in unique if not _nearer_paycheck(session, line, row)]
    if not unique:
        return 0
    claimed = _transfer_claims(session)
    unique = [(line, row) for line, row in unique if row.id not in claimed]
    keys = bank_keys(session, [row.id for _, row in unique])
    memory = memory_keys(session, [row.id for _, row in unique])
    attached = 0
    for line, row in unique:
        fingerprint = _fingerprint(line, [keys[row.id]])
        card = _card(session, fingerprint)
        if card is not None and card.status == suggestions_service.STATUS_REJECTED:
            continue  # "not this one", or detached before: remembered
        if _rejected_any(session, line, memory[row.id]):
            continue  # rejected as the pending this posted row replaced
        if card is not None and (card.draft or {}).get("taken_back"):
            continue  # the re-check took it back once: the person decides
        try:
            # The split first, then its rows: every backing writer takes them
            # in this order (``splits._plan``, ``accept_card``, ``undo_card``).
            head = ledger_service.lock_transaction(session, line.head.id, skip_locked=True)
            locked = ledger_service.lock_transaction(session, row.id, skip_locked=True)
        except (ledger_service.RowBusy, ledger_service.NotFoundError) as exc:
            log.info("split backing attach skipped", row_id=str(row.id), reason=str(exc))
            continue
        if not _is_live_head(session, head):
            continue
        if card is not None:
            # The card last (split, rows, card), read afresh under its lock: a
            # person's reject or accept committed since the read above stands,
            # and one in progress holds the card, so the step leaves it for
            # the next pass rather than wait (#627 release review L1).
            card = _lock_card(session, card, skip_locked=True)
            if card is None:
                log.info("split backing attach skipped", row_id=str(row.id), reason="card busy")
                continue
            if card.status not in (
                suggestions_service.STATUS_OPEN,
                suggestions_service.STATUS_WITHDRAWN,
            ) or (card.draft or {}).get("taken_back"):
                continue
        # Read the line again under the locks: a person may have backed it
        # (a backing-only re-split keeps the split's id) since the survey.
        still = next(
            (
                ln
                for ln in lines_of(session, head)
                if (ln.index, ln.ref.target, core.quantize(ln.ref.amount))
                == (line.index, line.ref.target, core.quantize(line.ref.amount))
            ),
            None,
        )
        if still is None or locked.id not in {r.id for r in eligible_rows(session, still)}:
            continue  # backed, changed, or the row moved on since the survey
        splits.attach_rows(
            session,
            head=head,
            line=still.ref,
            rows=[locked],
            token=None,
            automatic=True,
            suggestion_id=card.id if card is not None else None,
        )
        if card is None:
            card, _ = _create_card(
                session,
                line=still,
                rows=[locked],
                keys=[keys[row.id]],
                source=suggestions_service.SOURCE_AUTOMATIC,
                automatic=True,
                actor_token_id=None,
            )
        _decide_system(
            session,
            card,
            status=suggestions_service.STATUS_ACCEPTED,
            actor_token_id=None,
            reason="automatic",
            head=head,
            source=suggestions_service.SOURCE_AUTOMATIC,
        )
        attached += 1
    if attached:
        withdraw_stale(session, actor_token_id=None, skip_locked=True)
        log.info("split backing attached", attached=attached)
    return attached


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def _groups(
    line: OpenLine, rows: list[Transaction], fetch_of: dict[uuid.UUID, Any]
) -> list[list[Transaction]]:
    """The whole set of ``rows`` dated on one day and delivered by one fetch
    (by their lineage root's fetch), for each such set of two or more rows
    whose legs sum exactly to the line's leg. No subset is ever searched."""
    sets: dict[tuple[date, Any], list[Transaction]] = defaultdict(list)
    for row in rows:
        fetch = fetch_of.get(row.id)
        if fetch is not None:
            sets[(row.date, fetch)].append(row)
    return [
        members
        for members in sets.values()
        if 2 <= len(members) <= splits.MAX_BACKING_ROWS
        and sum((_leg(r) for r in members), Decimal(0)) == line.ref.leg
    ]


def _fetches(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, Any]:
    """row id -> the fetch that delivered its bank line (its lineage root's
    ``source_fetch_id``; a correction's replacement carries none itself)."""
    if not rows:
        return {}
    roots = bank_lineage.lineage_roots(session, [r.id for r in rows])
    fetch_of_root = dict(
        session.execute(
            select(Transaction.id, Transaction.source_fetch_id).where(
                Transaction.id.in_(set(roots.values()))
            )
        ).all()
    )
    return {row.id: fetch_of_root.get(roots[row.id]) for row in rows}


def _offer(
    session: Session,
    line: OpenLine,
    rows: list[Transaction],
    stats: dict[str, int],
    actor_token_id: uuid.UUID | None,
) -> None:
    keys_of = bank_keys(session, [r.id for r in rows])
    keys = [keys_of[r.id] for r in rows]
    if len(rows) == 1 and _rejected_any(
        session, line, memory_keys(session, [rows[0].id])[rows[0].id]
    ):
        return  # rejected as the pending this posted row replaced
    card = _card(session, _fingerprint(line, keys))
    if card is None:
        _, created = _create_card(
            session,
            line=line,
            rows=rows,
            keys=keys,
            source=suggestions_service.SOURCE_DETECTED,
            automatic=False,
            actor_token_id=actor_token_id,
        )
        if created:
            stats["split_backing_cards_created"] += 1
    elif card.status == suggestions_service.STATUS_WITHDRAWN:
        # Eligible again (a transfer unlinked, a match released): the same
        # question, asked again with what it names now.
        card.status = suggestions_service.STATUS_OPEN
        card.decided_at = None
        card.decided_by = None
        taken_back = bool((card.draft or {}).get("taken_back"))
        card.draft = {**_draft(line, rows, automatic=False).stored(), "taken_back": taken_back}
        card.updated_at = datetime.now(UTC)
        session.flush()
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="suggestion.reopen",
            entity_type="suggestion",
            entity_id=card.id,
            before={"status": suggestions_service.STATUS_WITHDRAWN},
            after={"status": suggestions_service.STATUS_OPEN, "fingerprint": card.fingerprint},
        )
        stats["split_backing_cards_created"] += 1


def sync_cards(session: Session, *, actor_token_id: uuid.UUID | None = None) -> dict[str, int]:
    """The inbox side (decision 180), after the transfer pass: withdraw open
    cards that stopped being eligible, then offer a card for each (line,
    exact row) the automatic step left, and for a line with no exact row,
    for each whole same-day set from one fetch that sums exactly. A
    rejected card is never offered again. Never writes to the ledger."""
    stats = {"split_backing_cards_created": 0, "split_backing_cards_withdrawn": 0}
    stats["split_backing_cards_withdrawn"] = withdraw_stale(
        session, actor_token_id=actor_token_id, skip_locked=True
    )
    lines = open_lines(session)
    if not lines:
        return stats
    survey = _survey(session, lines)
    for line in lines:
        exact = survey.exact[line.key]
        if exact:
            for row in exact:
                _offer(session, line, [row], stats, actor_token_id)
            continue
        rows = survey.eligible[line.key]
        if len(rows) < 2:
            continue
        for members in _groups(line, rows, _fetches(session, rows)):
            _offer(session, line, members, stats, actor_token_id)
    return stats


@dataclass(frozen=True)
class _Resolved:
    head: Transaction
    line: OpenLine
    rows: list[Transaction]


def resolve(session: Session, card: Suggestion) -> _Resolved | None:
    """What an open card names now, when it is still eligible: the live
    split head (followed through re-splits), its unbacked line of that
    target and amount, and the rows (followed along their bank lines), each
    still eligible for it and together summing exactly to its leg. None
    when any of that stopped holding."""
    draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
    head_id = bank_lineage.current_rows(session, [draft.split_transaction_id])[
        draft.split_transaction_id
    ]
    heads = _load_heads(session, [head_id])
    head = heads[0] if heads else None
    if head is None or not _is_live_head(session, head):
        return None
    amount = core.quantize(draft.line_amount)
    line = next(
        (
            ln
            for ln in lines_of(session, head)
            if ln.ref.target == draft.line_target and core.quantize(ln.ref.amount) == amount
        ),
        None,
    )
    if line is None:
        return None
    wanted = [r.id for r in draft.rows]
    current = bank_lineage.current_rows(session, wanted)
    eligible = {row.id: row for row in eligible_rows(session, line)}
    rows = [eligible.get(current[i]) for i in wanted]
    if any(row is None for row in rows):
        return None
    found = [row for row in rows if row is not None]
    if len({row.id for row in found}) != len(found):
        return None
    if sum((_leg(row) for row in found), Decimal(0)) != line.ref.leg:
        return None
    return _Resolved(head=head, line=line, rows=found)


def withdraw_stale(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None,
    skip: uuid.UUID | None = None,
    skip_locked: bool = False,
) -> int:
    """Withdraw every open split_backing card whose line or rows stopped
    being eligible (the line was backed, a row merged elsewhere, linked,
    matched, settled a bill, corrected away or voided; the split removed).
    Open cards are few, so each is re-read. ``skip`` is the card being
    decided; ``skip_locked`` (the automatic passes) leaves a card a person
    holds for the next pass instead of waiting for it. Returns how many it
    withdrew."""
    cards = list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == KIND, Suggestion.status == suggestions_service.STATUS_OPEN
            )
        ).scalars()
    )
    withdrawn = 0
    for card in cards:
        if card.id == skip or resolve(session, card) is not None:
            continue
        if skip_locked and _lock_card(session, card, skip_locked=True) is None:
            continue
        if suggestions_service._withdraw_orphan(
            session, card, actor_token_id=actor_token_id, reason="no_longer_eligible"
        ):
            withdrawn += 1
    return withdrawn


def accept_card(session: Session, card: Suggestion, *, token: ApiToken) -> Transaction:
    """Accept an open card: attach what it names (write scope, checked by
    ``suggestions.decide``). A card whose line or rows moved on is withdrawn
    and refused (``SuggestionWithdrawn``). Returns the split head."""
    found = resolve(session, card)
    if found is None:
        suggestions_service._withdraw_orphan(
            session, card, actor_token_id=token.id, reason="no_longer_eligible"
        )
        raise suggestions_service.SuggestionWithdrawn(
            "this row no longer fits the split line — the line was backed or changed, or a row"
            " was linked, matched, corrected or voided; the suggestion is withdrawn"
        )
    # The split first, then its rows, then the card (every backing writer's
    # order); then read the card's decision and resolve again: a reject, or
    # a backing, made while this waited wins (#627 release review L1).
    ledger_service.lock_rows(session, [found.head])
    ledger_service.lock_rows(session, found.rows)
    _lock_card(session, card, skip_locked=False)
    if card.status == suggestions_service.STATUS_WITHDRAWN:
        raise suggestions_service.SuggestionWithdrawn(
            "this row no longer fits the split line — it was backed or changed meanwhile; the"
            " suggestion is withdrawn"
        )
    if card.status != suggestions_service.STATUS_OPEN:
        raise suggestions_service.SuggestionError(f"suggestion is already {card.status}")
    again = resolve(session, card)
    if again is None or [r.id for r in again.rows] != [r.id for r in found.rows]:
        suggestions_service._withdraw_orphan(
            session, card, actor_token_id=token.id, reason="no_longer_eligible"
        )
        raise suggestions_service.SuggestionWithdrawn(
            "this row no longer fits the split line — it was backed or changed meanwhile; the"
            " suggestion is withdrawn"
        )
    found = again
    for row in found.rows:
        splits._check_backer(
            session,
            row,
            splits._Line(found.line.account, True, found.line.ref.amount, None),
            found.head,
        )
    splits.attach_rows(
        session,
        head=found.head,
        line=found.line.ref,
        rows=found.rows,
        token=token,
        automatic=False,
        suggestion_id=card.id,
    )
    withdraw_stale(session, actor_token_id=token.id, skip=card.id)
    return found.head


def accept_named(
    session: Session,
    *,
    head: Transaction,
    line: splits.LineRef,
    rows: list[Transaction],
    token: ApiToken,
) -> None:
    """An explicit re-split named ``rows`` for ``line``: an open card for
    exactly that line and those rows is accepted, as an explicit
    ``confirm_transfer`` accepts its pair card (decision 102). Other open
    cards it made stale are withdrawn by ``withdraw_stale``."""
    open_line = _line_ref(session, head, line)
    if open_line is None:
        return
    keys_of = bank_keys(session, [r.id for r in rows])
    card = _card(session, _fingerprint(open_line, [keys_of[r.id] for r in rows]))
    if card is not None and card.status == suggestions_service.STATUS_OPEN:
        suggestions_service._close_card(
            session,
            card,
            status=suggestions_service.STATUS_ACCEPTED,
            actor_token_id=token.id,
            reason="transaction.split",
            result=("transaction", head.id),
        )


def _line_ref(session: Session, head: Transaction, line: splits.LineRef) -> OpenLine | None:
    """``line`` of split ``head`` as an :class:`OpenLine` (backed or not):
    the identity a card's fingerprint is built from."""
    own = splits.own_leg(head)
    if own is None or not line.target.startswith("["):
        return None
    account = ledger_service.resolve_account(session, line.target[1:-1])
    return OpenLine(
        head=head,
        root=bank_lineage.correction_roots(session, [head.id])[head.id],
        ref=splits.LineRef(line.target, core.quantize(line.amount)),
        account=account,
        split_account=own.account,
    )


def remember_detach(
    session: Session,
    *,
    head: Transaction,
    line: splits.LineRef,
    rows: list[Transaction],
    keys: list[str],
    token: ApiToken | None,
    reason: str,
) -> None:
    """A detach is memory (decision 180): the card naming this line and these
    rows (by bank identity, ``bank_keys``) becomes rejected — accepted or
    open before, or created rejected now — so the automatic step never
    attaches them again and no card offers them."""
    open_line = _line_ref(session, head, line)
    if open_line is None:
        return
    card = _card(session, _fingerprint(open_line, keys))
    actor = token.id if token else None
    if card is None:
        card, _ = _create_card(
            session,
            line=open_line,
            rows=rows,
            keys=keys,
            source=suggestions_service.SOURCE_DETECTED,
            automatic=False,
            actor_token_id=actor,
        )
    _decide_system(
        session,
        card,
        status=suggestions_service.STATUS_REJECTED,
        actor_token_id=actor,
        reason=reason,
    )


def _attached_rows(
    session: Session, card: Suggestion
) -> tuple[Transaction, list[Transaction]] | None:
    """The live split and the rows of an accepted card that still back it
    (followed through a re-split and a pending's posted successor), or None
    when they no longer do."""
    draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
    wanted = [r.id for r in draft.rows]
    current = bank_lineage.current_rows(session, wanted)
    rows = _load_heads(session, [current[i] for i in wanted])
    if len(rows) != len(wanted):
        return None
    heads = {row.superseded_by for row in rows}
    if len(heads) != 1 or any(row.status != core.Status.VOID.value for row in rows):
        return None
    (head_id,) = heads
    if head_id is None:
        return None
    head = session.get(Transaction, head_id)
    if head is None or not _is_live_head(session, head):
        return None
    if {b.id for b in splits.current_backers(session, head)} < {row.id for row in rows}:
        return None
    return head, rows


def undo_card(session: Session, card: Suggestion, *, token: ApiToken) -> Suggestion:
    """Take back a decision on a split_backing card (write scope, checked by
    the caller): an accepted card's rows are detached exactly
    (``splits.detach_rows``), which rejects the card so nothing attaches
    them again; a rejected card is opened again when its line and rows still
    fit. Refused otherwise. Returns the card."""
    before = {"status": card.status}
    if card.status == suggestions_service.STATUS_ACCEPTED:
        found = _attached_rows(session, card)
        if found is None:
            raise suggestions_service.SuggestionError(
                "these rows no longer back that split line; nothing to undo"
            )
        head, rows = found
        # The split first, then its rows (``splits`` LOCK ORDER); then read
        # again: the automatic re-check may have detached them meanwhile.
        ledger_service.lock_rows(session, [head])
        ledger_service.lock_rows(session, rows)
        session.refresh(card, with_for_update=True)
        again = (
            _attached_rows(session, card)
            if card.status == suggestions_service.STATUS_ACCEPTED
            else None
        )
        if again is None or {r.id for r in again[1]} != {r.id for r in rows}:
            raise suggestions_service.SuggestionError(
                "these rows were detached meanwhile; nothing to undo"
            )
        splits.detach_rows(
            session, head=head, rows=rows, token=token, reason="undo", suggestion_id=card.id
        )
        session.refresh(card)
        if card.status != suggestions_service.STATUS_REJECTED:
            _decide_system(
                session,
                card,
                status=suggestions_service.STATUS_REJECTED,
                actor_token_id=token.id,
                reason="undo",
            )
    elif card.status == suggestions_service.STATUS_REJECTED:
        if resolve(session, card) is None:
            raise suggestions_service.SuggestionError(
                "these rows no longer fit that split line; nothing to undo"
            )
        card.status = suggestions_service.STATUS_OPEN
        card.reject_scope = None
        card.decided_at = None
        card.decided_by = None
        card.updated_at = datetime.now(UTC)
        session.flush()
    else:
        raise suggestions_service.SuggestionError(
            f"suggestion is {card.status}; only a decided card can be undone"
        )
    audit.record(
        session,
        actor_token_id=token.id,
        action="suggestion.undo",
        entity_type="suggestion",
        entity_id=card.id,
        before=before,
        after={"status": card.status},
    )
    return card


# ---------------------------------------------------------------------------
# Done for you, and the split editor's line states
# ---------------------------------------------------------------------------


def list_attached_automatically(
    session: Session, *, days: int = LISTED_DAYS, account_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """What the automatic step attached in the last ``days`` days and still
    backs its line, newest first: Done for you lists it beside what
    schedules' rules confirmed, with Undo (``POST /suggestions/{id}/undo``).
    ``account_id`` keeps attaches on that account (the line's) or on the
    split's own account. The cards are few (an attach a paycheck at most),
    so each is checked."""
    since = clock.ledger_now() - timedelta(days=days)
    stmt = (
        select(Suggestion)
        .where(
            Suggestion.kind == KIND,
            Suggestion.status == suggestions_service.STATUS_ACCEPTED,
            Suggestion.source == suggestions_service.SOURCE_AUTOMATIC,
            Suggestion.decided_at >= since,
        )
        .order_by(Suggestion.decided_at.desc(), Suggestion.id)
    )
    if account_id is not None:
        stmt = stmt.where(
            (Suggestion.subject_account_id == account_id)
            | (Suggestion.counterparty_account_id == account_id)
        )
    items: list[dict[str, Any]] = []
    for card in session.execute(stmt).scalars():
        found = _attached_rows(session, card)
        if found is None:
            continue
        head, rows = found
        draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
        account = session.get(Account, card.subject_account_id) if card.subject_account_id else None
        items.append(
            {
                "suggestion_id": card.id,
                "split_transaction_id": head.id,
                "label": draft.payee or draft.split_account,
                "account_id": card.subject_account_id,
                "account_name": account.name if account is not None else draft.account,
                "line_target": draft.line_target,
                "split_date": draft.split_date,
                "posted_date": rows[0].date,
                "posted_amount": sum((_leg(r) for r in rows), Decimal(0)),
                "rows": len(rows),
                "decided_at": card.decided_at,
            }
        )
    return items


def attached_automatically_count(
    session: Session, *, days: int = LISTED_DAYS, account_id: uuid.UUID | None = None
) -> int:
    """How many rows ``list_attached_automatically`` lists (the same check;
    the cards in the window are few)."""
    return len(list_attached_automatically(session, days=days, account_id=account_id))


def line_states(session: Session, head: Transaction) -> dict[tuple[str, Decimal], dict[str, Any]]:
    """(line target, amount) -> what the split editor shows beside an
    ``[Account]`` line beyond its backing ids: ``backed_automatically``
    ({at, suggestion_id}) when the automatic step attached the rows that
    back it, and ``suggestion_id`` when an open card waits for it."""
    states: dict[tuple[str, Decimal], dict[str, Any]] = {}
    if head.split_account_id is None:
        return states
    root = bank_lineage.correction_roots(session, [head.id])[head.id]
    cards = session.execute(
        select(Suggestion)
        .where(
            Suggestion.kind == KIND,
            Suggestion.fingerprint.startswith(
                f"{suggestions_service.SPLIT_BACKING_PREFIX}{root}:", autoescape=True
            ),
            Suggestion.status.in_(
                (suggestions_service.STATUS_OPEN, suggestions_service.STATUS_ACCEPTED)
            ),
        )
        .order_by(Suggestion.created_at, Suggestion.id)
    ).scalars()
    backers = {b.id for b in splits.current_backers(session, head)}
    for card in cards:
        draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
        key = (draft.line_target, core.quantize(draft.line_amount))
        state = states.setdefault(key, {})
        if card.status == suggestions_service.STATUS_OPEN:
            state.setdefault("suggestion_id", card.id)
        elif card.source == suggestions_service.SOURCE_AUTOMATIC:
            current = bank_lineage.current_rows(session, [r.id for r in draft.rows])
            if set(current.values()) <= backers:
                state["backed_automatically"] = {"at": card.decided_at, "suggestion_id": card.id}
    return states


def unbacked_waiting(session: Session, txs: list[Transaction]) -> set[uuid.UUID]:
    """The splits among ``txs`` (a register page) a person or an agent made
    with an ``[Account]`` line on a bank-connected account that no bank row
    backs, dated more than ``BACKING_WINDOW_DAYS`` ago: the register's "no
    matching row yet" badge. A line on an account with no feed is Purser's
    own leg by design and never badged. One query for the page's backers;
    by account, a line is short of backing when the rows backing it sum to
    less than its legs on that account."""
    cutoff = clock.ledger_today() - timedelta(days=BACKING_WINDOW_DAYS)
    splits_ = [
        t
        for t in txs
        if t.split_account_id is not None
        and t.status in matching.MATCHABLE_STATUSES
        and t.origin in splits.USER_ORIGINS
        and t.date < cutoff
    ]
    if not splits_:
        return set()
    from purser import transfers  # function-local: transfers imports matching

    backed: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = defaultdict(Decimal)
    for head_id, account_id, amount in session.execute(
        select(Transaction.superseded_by, Posting.account_id, Posting.amount)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.superseded_by.in_([t.id for t in splits_]),
            Transaction.status == core.Status.VOID.value,
            transfers.linked_original_clause(),
            Account.is_virtual.is_(False),
        )
    ).all():
        if head_id is not None:
            backed[(head_id, account_id)] += Decimal(amount)
    out: set[uuid.UUID] = set()
    for t in splits_:
        legs: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
        for p in t.postings:
            if (
                p.account_id != t.split_account_id
                and not p.account.is_virtual
                and p.account.connection_id is not None
            ):
                legs[p.account_id] += Decimal(p.amount)
        if any(
            core.quantize(backed[(t.id, account_id)]) != core.quantize(total)
            for account_id, total in legs.items()
        ):
            out.add(t.id)
    return out
