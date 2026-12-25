"""One-to-one: a destination's bank row settles a waiting split entry, as an
ordinary match (issue #1042 A2, DESIGN §3.3/§5/§6, decision 185; replaces
decision 180's attach, keeps its card kind ``split_backing``).

A split entry (an ``[Account]`` line of a person's or an agent's split,
``merges``) waits for its account's own feed row. When the row arrives it
is settled the way the matcher settles a hand entry (#824): automatically
when certain, otherwise offered as a card, one click to accept. Settling is
a :func:`merges.merge` of the one entry and the row (or, for a feed that
sends one row per fund, the whole same-day set from one fetch).

**Certain** (``settle_arrivals``, at import before the transfer pass and the
true-up, and first in the daily job): the row is posted, its amount is the
entry's leg exactly, it is dated from ``ROW_WINDOW_BEFORE_DAYS`` before to
``ROW_WINDOW_AFTER_DAYS`` after the split, no other entry could take it
except entries interchangeable with this one (the same account, the same
amount and the same payer — then the oldest waiting entry takes the
earliest row, which is balance-neutral), the transfer planner finds no
counterpart for it, no other paycheck from the split's payer is as near
to it as the split, and nobody rejected or undid that pair. Recorded as an
accepted ``split_backing`` card (source ``automatic``): Done for you lists
it, with Undo (an unmerge, remembered). The separate household setting of
decision 180 is retired: a split entry follows the matcher, automatic when
certain like a hand entry, unless the household option is "Recommend"
(decision 186): then every pair is a card.

Everything less certain is a card; **several entries for one row is never
a card or automatic** (rule 4): Needs attention lists a combination the
evidence supports (``merges.supported_combinations``, decision 227) for a
person or their agent to review and merge.
"""

import uuid
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, audit, clock, matching, merges, splits, voids
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import suggestions as suggestions_service
from purser.core import ledger as core
from purser.logging import get_logger
from purser.models import Account, ApiToken, Merge, Posting, Suggestion, Transaction

if TYPE_CHECKING:
    from purser.rules import DeclaredPair

log = get_logger(__name__)

KIND = suggestions_service.KIND_SPLIT_BACKING
# The automatic step and the cards look at entries this recent: a first pass
# over a long history never settles anything old on its own (an older entry
# no bank row fits is the register's account reconciliation, decision 228).
LINE_WINDOW_DAYS = 45
ROW_WINDOW_BEFORE_DAYS = merges.ROW_WINDOW_BEFORE_DAYS
ROW_WINDOW_AFTER_DAYS = merges.ROW_WINDOW_AFTER_DAYS
# Done for you lists automatic settlements this recent (#705).
LISTED_DAYS = matching.RULE_CONFIRMED_DAYS
# For this many days after an automatic settlement, every sync and daily job
# asks whether the transfer planner would now pair the row; if so it is
# unmerged and offered as a card (a transfer's other side a sync later).
RECHECK_DAYS = 7
REASON_TRANSFER_COUNTERPART = merges.REASON_TRANSFER_COUNTERPART

bank_keys = merges.bank_keys


# ---------------------------------------------------------------------------
# The survey
# ---------------------------------------------------------------------------


def open_lines(session: Session) -> list[merges.Entry]:
    """The entries the automatic step and the cards look at
    (``merges.is_matchable``): those of the last ``LINE_WINDOW_DAYS``."""
    since = clock.ledger_today() - timedelta(days=LINE_WINDOW_DAYS)
    return merges.matchable_entries(session, since=since)


def _leg(row: Transaction, account_id: uuid.UUID) -> Decimal:
    return merges._leg_on(row, account_id)


def eligible_rows(session: Session, entry: merges.Entry) -> list[Transaction]:
    """The rows that could settle ``entry`` by account and date, whatever
    their amount (``merges.row_refusal``), in date order."""
    rows = merges._load(
        session,
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == entry.account.id,
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                Transaction.date >= entry.date - timedelta(days=ROW_WINDOW_BEFORE_DAYS),
                Transaction.date <= entry.date + timedelta(days=ROW_WINDOW_AFTER_DAYS),
                bank_lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
            .distinct()
        ).scalars(),
    )
    from purser import transfers

    if merges.feed_connected(entry.account):
        from purser import clearing

        file_rows = clearing.file_history_ids(session, [row.id for row in rows])
        rows = [row for row in rows if row.id not in file_rows]
    out = [
        r
        for r in rows
        if not transfers.is_transfer(r) and merges.row_refusal(session, r, entry.account) is None
    ]
    out.sort(key=lambda r: (r.date, r.created_at, r.id))
    return out


@dataclass
class _Survey:
    lines: list[merges.Entry]
    eligible: dict[tuple[uuid.UUID, int], list[Transaction]]
    exact: dict[tuple[uuid.UUID, int], list[Transaction]]
    exact_for: dict[uuid.UUID, set[tuple[uuid.UUID, int]]]


def _survey(
    session: Session, lines: list[merges.Entry], *, exclude: Collection[uuid.UUID] = ()
) -> _Survey:
    """``exclude`` leaves rows out, as if already settled or linked: a
    preview of a link not made yet (decision 241)."""
    eligible: dict[tuple[uuid.UUID, int], list[Transaction]] = {}
    exact: dict[tuple[uuid.UUID, int], list[Transaction]] = {}
    exact_for: dict[uuid.UUID, set[tuple[uuid.UUID, int]]] = defaultdict(set)
    for line in lines:
        rows = [r for r in eligible_rows(session, line) if r.id not in exclude]
        eligible[line.key] = rows
        exact[line.key] = [r for r in rows if _leg(r, line.account.id) == line.leg]
        for row in exact[line.key]:
            exact_for[row.id].add(line.key)
    return _Survey(lines=lines, eligible=eligible, exact=exact, exact_for=exact_for)


def _payer(session: Session, entry: merges.Entry) -> frozenset[uuid.UUID]:
    if entry.head.payee_id is None:
        return frozenset({entry.head.id})  # no payee: interchangeable with nothing
    return frozenset(splits._payee_group(session, entry.head.payee_id))


def _fingerprint(entry: merges.Entry, keys: list[str]) -> str:
    return suggestions_service.split_backing_fingerprint(
        entry.root, entry.account.id, entry.amount, keys
    )


def _draft(
    entry: merges.Entry,
    rows: list[Transaction],
    *,
    automatic: bool,
    merge_id: uuid.UUID | None = None,
) -> suggestions_service.SplitBackingDraft:
    split_account = next(
        (p.account for p in entry.head.postings if p.account_id == entry.head.split_account_id),
        None,
    )
    return suggestions_service.SplitBackingDraft(
        split_transaction_id=entry.head.id,
        split_account=str(split_account.path) if split_account is not None else "",
        split_date=entry.date,
        payee=entry.head.payee.name if entry.head.payee else None,
        line_target=f"[{entry.account.path}]",
        line_amount=core.quantize(entry.amount),
        account=str(entry.account.path),
        rows=[
            suggestions_service.SplitBackingRow(
                id=row.id, date=row.date, amount=_leg(row, entry.account.id), status=row.status
            )
            for row in rows
        ],
        automatic=automatic,
        merge_id=merge_id,
    )


def _card(session: Session, fingerprint: str) -> Suggestion | None:
    return session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()


def _lock_card(session: Session, card: Suggestion, *, skip_locked: bool) -> Suggestion | None:
    """``card`` locked and read afresh — LAST, after the account, the split
    and the rows (the LOCK ORDER in ``merges``). An automatic pass passes
    ``skip_locked`` and gets None while a person holds the card."""
    return session.execute(
        select(Suggestion)
        .where(Suggestion.id == card.id)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _create_card(
    session: Session,
    *,
    entry: merges.Entry,
    rows: list[Transaction],
    keys: list[str],
    source: str,
    automatic: bool,
    actor_token_id: uuid.UUID | None,
    merge_id: uuid.UUID | None = None,
) -> tuple[Suggestion, bool]:
    draft = _draft(entry, rows, automatic=automatic, merge_id=merge_id)
    return suggestions_service._create_once(
        session,
        kind=KIND,
        draft=draft.stored(),
        source=source,
        fingerprint=_fingerprint(entry, keys),
        subject_account_id=entry.account.id,
        subject_payee_id=entry.head.payee_id,
        counterparty_account_id=entry.head.split_account_id,
        evidence={
            "occurrences": [
                {"date": row.date.isoformat(), "amount": str(_leg(row, entry.account.id))}
                for row in rows
            ]
        },
        confidence=None,
        detector=suggestions_service.SPLIT_BACKING_DETECTOR,
        detector_version=1,
        actor_token_id=actor_token_id,
        event_payload={
            "transaction_id": str(entry.head.id),
            "account": str(entry.account.path),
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
    head_id: uuid.UUID | None = None,
    source: str | None = None,
    merge_id: uuid.UUID | None = None,
) -> None:
    """Close ``card`` as ``status`` on Purser's behalf (the automatic step,
    an unmerge), with its audit row and ``suggestion.decided`` event."""
    if card.status == status:
        return
    if source is not None:
        card.source = source
        if source == suggestions_service.SOURCE_AUTOMATIC:
            card.draft = {**card.draft, "automatic": True}
    if merge_id is not None:
        card.draft = {**card.draft, "merge_id": str(merge_id)}
    if status == suggestions_service.STATUS_ACCEPTED:
        card.status = suggestions_service.STATUS_OPEN  # a withdrawn card it settles
    session.flush()
    suggestions_service._close_card(
        session,
        card,
        status=status,
        actor_token_id=actor_token_id,
        reason=reason,
        result=("transaction", head_id) if head_id is not None else None,
    )


def memory_keys(session: Session, row_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    """row id -> every bank identity a rejection of the row may be filed
    under: its own and each earlier row's of its bank line (a pending this
    posted row replaced), so "not this one" said of a pending holds once it
    posts."""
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


def _rejected_any(session: Session, entry: merges.Entry, keys: list[str]) -> bool:
    fingerprints = [_fingerprint(entry, [key]) for key in keys]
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


# ---------------------------------------------------------------------------
# The automatic step
# ---------------------------------------------------------------------------


def _nearer_paycheck(session: Session, entry: merges.Entry, row: Transaction) -> bool:
    """Whether another live, unsplit row from the split's payer on the
    split's own account is at least as near in date to ``row`` as the split
    is: that row is probably the paycheck ``row`` belongs to."""
    head = entry.head
    if head.payee_id is None or head.split_account_id is None:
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
                Posting.account_id == head.split_account_id,
                bank_lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
            .limit(1)
        ).first()
        is not None
    )


def _transfer_claims(session: Session, declared: "list[DeclaredPair]") -> set[uuid.UUID]:
    """The rows the transfer planner finds a counterpart for: every row of a
    transfer candidate pair and every row the auto-link plan would absorb
    or merge. Such a row gets a card, never an automatic settlement.
    ``declared`` is the rules the plan runs with: the active set, or for a
    projection that set with the rule being previewed (decision 241)."""
    from purser import transfers  # function-local: transfers imports matching

    claimed = {
        row_id
        for _, outgoing, incoming in transfers.candidate_pairs(session, automatic=True)
        for row_id in (outgoing.id, incoming.id)
    }
    plan = transfers.plan_auto_links(session, declared)
    claimed |= {a.row.id for a in plan.absorbs}
    claimed |= {row_id for m in plan.merges for row_id in (m.outgoing.id, m.incoming.id)}
    return claimed


def _certain_pairs(session: Session, survey: _Survey) -> list[tuple[merges.Entry, Transaction]]:
    """The (entry, row) pairs certain enough to settle on their own (A2):
    for each group of interchangeable entries (one account, one leg, one
    payer), the exact rows no entry outside the group could take, when
    there are no more of them than entries, paired oldest entry with
    earliest row, each row inside its entry's window."""
    groups: dict[tuple[uuid.UUID, Decimal, frozenset[uuid.UUID]], list[merges.Entry]] = defaultdict(
        list
    )
    for entry in survey.lines:
        groups[(entry.account.id, entry.leg, _payer(session, entry))].append(entry)
    out: list[tuple[merges.Entry, Transaction]] = []
    for members in groups.values():
        keys = {e.key for e in members}
        rows: dict[uuid.UUID, Transaction] = {}
        for entry in members:
            for row in survey.exact[entry.key]:
                rows[row.id] = row
        # A row another (not interchangeable) entry could take is a card.
        free = [r for r in rows.values() if survey.exact_for[r.id] <= keys]
        if len(free) != len(rows):
            continue
        # More exact rows than entries (an employer match of the same
        # figure beside the deferrals): which ones are the entries' is a
        # guess, so every one is a card.
        if len(free) > len(members):
            continue
        free.sort(key=lambda r: (r.date, r.created_at, r.id))
        members.sort(key=lambda e: (e.head.date, e.head.created_at, e.head.id, e.index))
        taken: set[uuid.UUID] = set()
        for entry in members:
            mine = [
                r
                for r in free
                if r.id not in taken and r.id in {x.id for x in survey.exact[entry.key]}
            ]
            if not mine:
                continue
            row = mine[0]
            # One entry alone: exactly one exact row (two would be a guess).
            if len(members) == 1 and len(mine) != 1:
                break
            taken.add(row.id)
            out.append((entry, row))
    return out


@dataclass(frozen=True)
class Settlement:
    """An entry and the row that settles it on its own; ``rule_id`` is the
    transfer_link rule that covers the pair (decision 241), None for the
    certain-pair test (A2)."""

    entry: merges.Entry
    row: Transaction
    rule_id: uuid.UUID | None = None


def _covered(survey: _Survey, declared: "list[DeclaredPair]") -> list[Settlement]:
    """The pairs an active transfer_link rule settles (decision 241): the
    rule declares the split's own account and the entry's account, its
    amount, start and payee test hold (on the split or the row), and the row
    is inside the rule's window of the split. As for a transfer pair
    (decision 205) the pair settles only as the only fit of both its sides:
    every exact fit inside that window is a rival, covered or not."""
    from purser import rules as rules_service

    windows = {p.rule_id: p.window_days for p in declared}
    line_of = {line.key: line for line in survey.lines}
    out: list[Settlement] = []
    for entry in survey.lines:
        own = entry.head.split_account_id
        if own is None or own == entry.account.id:
            continue
        for row in survey.exact[entry.key]:
            gap = abs((row.date - entry.date).days)
            rule_id = rules_service.pair_declared(
                declared,
                own,
                entry.account.id,
                entry.leg,
                entry.date,
                gap_days=gap,
                legs=(entry.head, row),
            )
            if rule_id is None:
                continue
            window = windows[rule_id]
            rival_rows = [
                r
                for r in survey.exact[entry.key]
                if r.id != row.id and abs((r.date - entry.date).days) <= window
            ]
            rival_entries = [
                key
                for key in survey.exact_for[row.id]
                if key != entry.key and abs((row.date - line_of[key].head.date).days) <= window
            ]
            if not rival_rows and not rival_entries:
                out.append(Settlement(entry=entry, row=row, rule_id=rule_id))
    return out


def plan_settlements(
    session: Session,
    survey: _Survey,
    declared: "list[DeclaredPair]",
    *,
    rule_id: uuid.UUID | None = None,
) -> list[Settlement]:
    """Every settlement the automatic step would make, without making any:
    first the pairs a transfer_link rule covers (:func:`_covered`), then the
    certain pairs (``_certain_pairs``) among what is left; each only when its
    row is posted, no other paycheck from the split's payer is nearer to it,
    the transfer planner claims no row of it (``declared`` is what the
    planner runs with), and nobody rejected or took back that pair. With
    ``rule_id``, only that rule's settlements: a rule's projection (the
    activation confirm, the link preview) counts what the step then makes.
    Whatever the household option says; the caller decides that."""
    covered = _covered(survey, declared)
    taken_entries = {s.entry.key for s in covered}
    taken_rows = {s.row.id for s in covered}
    pairs = covered + [
        Settlement(entry=e, row=r)
        for e, r in _certain_pairs(session, survey)
        if e.key not in taken_entries and r.id not in taken_rows
    ]
    if rule_id is not None:
        pairs = [p for p in pairs if p.rule_id == rule_id]
    pairs = [p for p in pairs if p.row.status == "posted"]
    pairs = [p for p in pairs if not _nearer_paycheck(session, p.entry, p.row)]
    if not pairs:
        return []
    claimed = _transfer_claims(session, declared)
    pairs = [p for p in pairs if p.row.id not in claimed]
    keys = bank_keys(session, [p.row.id for p in pairs])
    memory = memory_keys(session, [p.row.id for p in pairs])
    out: list[Settlement] = []
    for pair in pairs:
        card = _card(session, _fingerprint(pair.entry, [keys[pair.row.id]]))
        if card is not None and card.status == suggestions_service.STATUS_REJECTED:
            continue  # "not this one", or undone before: remembered
        if _rejected_any(session, pair.entry, memory[pair.row.id]):
            continue
        if card is not None and (card.draft or {}).get("taken_back"):
            continue  # the re-check took it back once: the person decides
        out.append(pair)
    return out


def project_rule(
    session: Session,
    declared: "list[DeclaredPair]",
    *,
    rule_id: uuid.UUID,
    accounts: frozenset[uuid.UUID],
    exclude: Collection[uuid.UUID] = (),
) -> list[Settlement]:
    """The settlements the rule ``rule_id`` (among ``declared``) would make
    now, over the entries on its two ``accounts``; ``exclude`` names rows and
    splits a link not made yet will take (decision 241)."""
    lines = [
        line
        for line in open_lines(session)
        if line.account.id in accounts and line.head.id not in exclude
    ]
    if not lines:
        return []
    survey = _survey(session, lines, exclude=exclude)
    return plan_settlements(session, survey, declared, rule_id=rule_id)


def settle_arrivals(session: Session) -> int:
    """The automatic step (A2, decision 241). First takes back any recent
    automatic settlement whose row the transfer planner would now pair
    (``recheck_automatic``); then makes every settlement
    :func:`plan_settlements` finds. A split, row or card another writer
    holds is left for the next pass. Returns how many entries it settled.
    The caller owns the commit. Under the household option "Recommend"
    (decision 186) it settles nothing: every pair is a card."""
    recheck_automatic(session)
    if not appsettings.matches_on_its_own():
        return 0
    lines = open_lines(session)
    if not lines:
        return 0
    from purser import rules as rules_service

    declared = rules_service.declared_pairs(rules_service.load_active(session))
    return settle(session, plan_settlements(session, _survey(session, lines), declared))


def settlement_key(pair: Settlement) -> tuple[str, uuid.UUID, uuid.UUID]:
    """A settlement's identity across two plans: the entry's split (its
    correction root) and the row (decision 241: what an edit adds)."""
    return ("split", pair.entry.root, pair.row.id)


def settle_for_rule(
    session: Session,
    rule_id: uuid.UUID,
    accounts: frozenset[uuid.UUID],
    *,
    only: Collection[tuple[str, uuid.UUID, uuid.UUID]] | None = None,
) -> int:
    """Make the settlements the rule ``rule_id`` covers now (with ``only``,
    those of them), whatever the household option: a person confirmed their
    count (decision 241)."""
    from purser import rules as rules_service

    declared = rules_service.declared_pairs(rules_service.load_active(session))
    declared.sort(key=lambda p: p.rule_id != rule_id)
    pairs = project_rule(session, declared, rule_id=rule_id, accounts=accounts)
    if only is not None:
        pairs = [p for p in pairs if settlement_key(p) in only]
    return settle(session, pairs)


def settle(session: Session, pairs: list[Settlement]) -> int:
    """Settle each pair as an automatic one-to-one match: the merge, its
    card accepted with source ``automatic`` (created when it had none), and
    for a rule's pair the rule's ``signal`` and ``applied_count``."""
    from purser import rules as rules_service

    keys = bank_keys(session, [p.row.id for p in pairs])
    settled = 0
    for pair in pairs:
        entry, row = pair.entry, pair.row
        card = _card(session, _fingerprint(entry, [keys[row.id]]))
        try:
            with session.begin_nested():
                made = merges.merge(
                    session,
                    entries=[merges.EntryRef(transaction_id=entry.head.id, line=entry.line)],
                    row_ids=[row.id],
                    token=None,
                    account_ref=str(entry.account.id),
                    automatic=True,
                    skip_locked=True,
                    suggestion_id=card.id if card is not None else None,
                    signal=f"rule:{pair.rule_id}" if pair.rule_id is not None else None,
                )
                if card is not None:
                    locked = _lock_card(session, card, skip_locked=True)
                    if locked is None or locked.status not in (
                        suggestions_service.STATUS_OPEN,
                        suggestions_service.STATUS_WITHDRAWN,
                    ):
                        raise _Skip()
        except (_Skip, merges.MergeError, ledger_service.RowBusy, ledger_service.RowChanged) as exc:
            log.info("split entry not settled", row_id=str(row.id), reason=str(exc))
            continue
        merge_id = uuid.UUID(made["merge_id"])
        head_id = bank_lineage.current_rows(session, [entry.head.id])[entry.head.id]
        if card is None:
            fresh = _entry_now(session, entry)
            card, _ = _create_card(
                session,
                entry=fresh or entry,
                rows=[_current(session, row.id)],
                keys=[keys[row.id]],
                source=suggestions_service.SOURCE_AUTOMATIC,
                automatic=True,
                actor_token_id=None,
                merge_id=merge_id,
            )
            record = session.get(Merge, merge_id)
            if record is not None:
                record.suggestion_id = card.id
        _decide_system(
            session,
            card,
            status=suggestions_service.STATUS_ACCEPTED,
            actor_token_id=None,
            reason="automatic",
            head_id=head_id,
            source=suggestions_service.SOURCE_AUTOMATIC,
            merge_id=merge_id,
        )
        if pair.rule_id is not None:
            rules_service.mark_applied(session, [pair.rule_id])
        settled += 1
    if settled:
        withdraw_stale(session, actor_token_id=None, skip_locked=True)
        log.info("split entries settled", settled=settled)
    return settled


class _Skip(Exception):
    """A card a person holds or decided meanwhile: leave the pair."""


# Decision 180's name for the automatic step, kept for its callers.
attach_arrivals = settle_arrivals


def _current(session: Session, row_id: uuid.UUID) -> Transaction:
    now = bank_lineage.current_rows(session, [row_id])[row_id]
    found = merges._load(session, [now])
    return found[0]


def _entry_now(session: Session, entry: merges.Entry) -> merges.Entry | None:
    head_id = bank_lineage.current_rows(session, [entry.head.id])[entry.head.id]
    heads = merges._load(session, [head_id])
    if not heads:
        return None
    return next(
        (e for e in merges.split_entries(session, heads[0]) if e.index == entry.index), None
    )


def _would_pair(session: Session, row: Transaction) -> bool:
    """Whether ``row``, a merge's record, would be in a transfer candidate
    pair if it were a standalone bank row again."""
    from purser import transfers  # function-local: transfers imports matching

    return any(
        row.id in (outgoing.id, incoming.id)
        for _, outgoing, incoming in transfers.candidate_pairs(session, extra=[row], automatic=True)
    )


def recheck_automatic(session: Session) -> int:
    """For ``RECHECK_DAYS`` after an automatic settlement, at every sync and
    in the daily job: when the transfer planner would now pair its row (the
    transfer's other side arrived later), unmerge it exactly without
    remembering a rejection and put its card back in the inbox, marked
    taken back (never settled on its own again). Returns how many it took
    back."""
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
        record = _merge_of_card(session, card)
        if record is None:
            continue
        rows = merges.record_rows(session, record)
        if not rows or not any(_would_pair(session, _standalone(session, r)) for r in rows):
            continue
        try:
            with session.begin_nested():
                if _lock_card(session, card, skip_locked=True) is None:
                    raise _Skip()
                if card.status != suggestions_service.STATUS_ACCEPTED:
                    raise _Skip()
                merges.unmerge(
                    session,
                    merge_id=record.id,
                    token=None,
                    reason=REASON_TRANSFER_COUNTERPART,
                    skip_locked=True,
                    remember=False,
                )
        except (_Skip, merges.MergeError, ledger_service.RowBusy, ledger_service.RowChanged):
            continue
        before = {"status": card.status, "source": card.source}
        card.status = suggestions_service.STATUS_OPEN
        card.source = suggestions_service.SOURCE_DETECTED
        card.draft = {**card.draft, "automatic": False, "taken_back": True, "merge_id": None}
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
        log.info("automatic split entry matches taken back", undone=undone)
    return undone


def _standalone(session: Session, row: Transaction) -> Transaction:
    """A record row as the transfer planner would see it standalone: the
    same row (the planner reads its real leg; its category leg is Purser's
    clearing, which the candidate list ignores for an ``extra`` row)."""
    return row


def _merge_of_card(session: Session, card: Suggestion) -> Merge | None:
    raw = (card.draft or {}).get("merge_id")
    if raw:
        record = session.get(Merge, uuid.UUID(str(raw)))
    else:
        record = (
            session.execute(
                select(Merge)
                .where(Merge.suggestion_id == card.id)
                .order_by(Merge.created_at.desc())
            )
            .scalars()
            .first()
        )
    if record is None or record.unmerged_at is not None:
        return None
    return record


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def _groups(
    entry: merges.Entry, rows: list[Transaction], fetch_of: dict[uuid.UUID, Any]
) -> list[list[Transaction]]:
    """The whole set of ``rows`` dated on one day and delivered by one fetch,
    for each such set of two or more rows whose legs sum exactly to the
    entry's leg (a feed that sends one row per fund). No subset is ever
    searched."""
    sets: dict[tuple[date, Any], list[Transaction]] = defaultdict(list)
    for row in rows:
        fetch = fetch_of.get(row.id)
        if fetch is not None:
            sets[(row.date, fetch)].append(row)
    return [
        members
        for members in sets.values()
        if 2 <= len(members) <= merges.MAX_ROWS
        and sum((_leg(r, entry.account.id) for r in members), Decimal(0)) == entry.leg
    ]


def _fetches(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, Any]:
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
    entry: merges.Entry,
    rows: list[Transaction],
    stats: dict[str, int],
    actor_token_id: uuid.UUID | None,
) -> None:
    keys_of = bank_keys(session, [r.id for r in rows])
    keys = [keys_of[r.id] for r in rows]
    if len(rows) == 1 and _rejected_any(
        session, entry, memory_keys(session, [rows[0].id])[rows[0].id]
    ):
        return
    card = _card(session, _fingerprint(entry, keys))
    if card is None:
        _, created = _create_card(
            session,
            entry=entry,
            rows=rows,
            keys=keys,
            source=suggestions_service.SOURCE_DETECTED,
            automatic=False,
            actor_token_id=actor_token_id,
        )
        if created:
            stats["split_backing_cards_created"] += 1
    elif card.status == suggestions_service.STATUS_WITHDRAWN:
        card.status = suggestions_service.STATUS_OPEN
        card.decided_at = None
        card.decided_by = None
        taken_back = bool((card.draft or {}).get("taken_back"))
        card.draft = {**_draft(entry, rows, automatic=False).stored(), "taken_back": taken_back}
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
    """The inbox side, after the transfer pass: withdraw open cards that
    stopped fitting, then offer a card for each (waiting entry, exact row)
    the automatic step left, and, for an entry with no exact row, for each
    whole same-day set from one fetch that sums exactly. Several entries
    for one row is never a card (rule 4). Never writes to the ledger."""
    stats = {"split_backing_cards_created": 0, "split_backing_cards_withdrawn": 0}
    stats["split_backing_cards_withdrawn"] = withdraw_stale(
        session, actor_token_id=actor_token_id, skip_locked=True
    )
    lines = open_lines(session)
    if not lines:
        return stats
    survey = _survey(session, lines)
    for entry in lines:
        exact = survey.exact[entry.key]
        if exact:
            for row in exact:
                _offer(session, entry, [row], stats, actor_token_id)
            continue
        rows = survey.eligible[entry.key]
        if len(rows) < 2:
            continue
        for members in _groups(entry, rows, _fetches(session, rows)):
            _offer(session, entry, members, stats, actor_token_id)
    return stats


@dataclass(frozen=True)
class _Resolved:
    entry: merges.Entry
    rows: list[Transaction]


def resolve(session: Session, card: Suggestion) -> _Resolved | None:
    """What an open card names now, when it still fits: the waiting entry
    (the split followed through corrections, its line of that account and
    amount) and the rows (followed along their bank lines), each still free
    and together summing exactly to its leg."""
    draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
    head_id = bank_lineage.current_rows(session, [draft.split_transaction_id])[
        draft.split_transaction_id
    ]
    heads = merges._load(session, [head_id])
    if not heads or not merges._is_live_head(session, heads[0]):
        return None
    amount = core.quantize(draft.line_amount)
    cover_cache: dict[uuid.UUID, merges.Coverage] = {}
    entry = None
    for candidate in merges.split_entries(session, heads[0]):
        if f"[{candidate.account.path}]" != draft.line_target or candidate.amount != amount:
            continue
        cover = cover_cache.setdefault(
            candidate.account.id, merges.coverage(session, candidate.account)
        )
        if merges.is_matchable(candidate, cover):
            entry = candidate
            break
    if entry is None:
        return None
    wanted = [r.id for r in draft.rows]
    current = bank_lineage.current_rows(session, wanted)
    eligible = {row.id: row for row in eligible_rows(session, entry)}
    rows = [eligible.get(current[i]) for i in wanted]
    if any(row is None for row in rows):
        return None
    found = [row for row in rows if row is not None]
    if len({row.id for row in found}) != len(found):
        return None
    if sum((_leg(row, entry.account.id) for row in found), Decimal(0)) != entry.leg:
        return None
    return _Resolved(entry=entry, rows=found)


def withdraw_stale(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None,
    skip: uuid.UUID | None = None,
    skip_locked: bool = False,
) -> int:
    """Withdraw every open split_backing card whose entry or rows stopped
    fitting (the entry settled or kept, a row merged, linked, matched,
    corrected or voided; the split removed)."""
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
    """Accept an open card: merge its entry and rows (write scope, checked
    by ``suggestions.decide``). A card whose entry or rows moved on is
    withdrawn and refused. Returns the split's head after the merge."""
    found = resolve(session, card)
    if found is None:
        suggestions_service._withdraw_orphan(
            session, card, actor_token_id=token.id, reason="no_longer_eligible"
        )
        raise suggestions_service.SuggestionWithdrawn(
            "this row no longer fits the split entry — the entry was matched or changed, or a "
            "row was linked, matched, corrected or voided; the suggestion is withdrawn"
        )
    try:
        made = merges.merge(
            session,
            entries=[merges.EntryRef(transaction_id=found.entry.head.id, line=found.entry.line)],
            row_ids=[r.id for r in found.rows],
            token=token,
            account_ref=str(found.entry.account.id),
            suggestion_id=card.id,
        )
    except merges.MergeError as exc:
        suggestions_service._withdraw_orphan(
            session, card, actor_token_id=token.id, reason="no_longer_eligible"
        )
        raise suggestions_service.SuggestionWithdrawn(
            f"this row no longer fits the split entry ({exc}); the suggestion is withdrawn"
        ) from exc
    # The card last (A10), read afresh: a reject committed meanwhile stands.
    _lock_card(session, card, skip_locked=False)
    if card.status != suggestions_service.STATUS_OPEN:
        raise suggestions_service.SuggestionError(f"suggestion is already {card.status}")
    card.draft = {**card.draft, "merge_id": made["merge_id"]}
    withdraw_stale(session, actor_token_id=token.id, skip=card.id)
    head_id = bank_lineage.current_rows(session, [found.entry.head.id])[found.entry.head.id]
    head = session.get(Transaction, head_id)
    assert head is not None
    return head


def after_merge(
    session: Session,
    *,
    entries: list[merges.Entry],
    rows: list[Transaction],
    keys: list[str],
    token: ApiToken | None,
    suggestion_id: uuid.UUID | None,
    head_id: uuid.UUID,
    merge_id: uuid.UUID,
) -> None:
    """A merge a person or an agent made of exactly what an open card
    offers accepts that card (as an explicit ``confirm_transfer`` accepts
    its pair card, decision 102); every other open card it made stale is
    withdrawn. ``suggestion_id`` is the card being decided, left to its
    caller."""
    if len(entries) == 1:
        card = _card(session, _fingerprint(entries[0], keys))
        if (
            card is not None
            and card.id != suggestion_id
            and card.status == suggestions_service.STATUS_OPEN
        ):
            card.draft = {**card.draft, "merge_id": str(merge_id)}
            suggestions_service._close_card(
                session,
                card,
                status=suggestions_service.STATUS_ACCEPTED,
                actor_token_id=token.id if token else None,
                reason="merge",
                result=("transaction", head_id),
            )
    withdraw_stale(
        session,
        actor_token_id=token.id if token else None,
        skip=suggestion_id,
        skip_locked=token is None,
    )


def _unmerge_card(
    session: Session, record: Merge
) -> tuple[Suggestion | None, merges.Entry, list[str], list[Transaction]] | None:
    """The card naming a one-to-one merge's entry and rows (None for the
    card when there is none yet), with that entry, the rows' bank keys and
    the rows; None when the merge is no one-to-one settlement or its entry
    is gone."""
    if len(record.entries) != 1 or not record.rows:
        return None
    entry_row = record.entries[0]
    head_id = bank_lineage.current_rows(session, [entry_row.split_root])[entry_row.split_root]
    heads = merges._load(session, [head_id])
    if not heads:
        return None
    entry = next(
        (
            e
            for e in merges.split_entries(session, heads[0])
            if e.account.id == record.account_id and e.leg == core.quantize(entry_row.amount)
        ),
        None,
    )
    if entry is None:
        return None
    keys = [r.bank_key for r in record.rows]
    rows = [
        r
        for r in merges._load(
            session,
            set(
                bank_lineage.current_rows(
                    session, [r.row_root for r in record.rows if r.row_root]
                ).values()
            ),
        )
    ]
    return _card(session, _fingerprint(entry, keys)), entry, keys, rows


def remember_unmerge(
    session: Session, record: Merge, *, token: ApiToken | None, reason: str
) -> None:
    """An unmerge of a one-to-one settlement is memory (decision 180's
    detach): the card naming that entry and those rows is marked rejected
    (accepted or open before, or created rejected now), so the automatic
    step never settles them again and no card offers them."""
    found = _unmerge_card(session, record)
    if found is None:
        return
    card, entry, keys, rows = found
    actor = token.id if token else None
    if card is None:
        card, _ = _create_card(
            session,
            entry=entry,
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


def forget_unmerge(session: Session, record: Merge, *, token: ApiToken | None, reason: str) -> None:
    """An unmerge that is no one's decision (undoing the match that split
    the row by its schedule, decision 189): the accepted card that recorded
    the settlement is withdrawn, so when the same split entry and row meet
    again the automatic step settles them as before."""
    found = _unmerge_card(session, record)
    if found is None or found[0] is None:
        return
    card = found[0]
    if card.status != suggestions_service.STATUS_ACCEPTED:
        return
    card.status = suggestions_service.STATUS_OPEN  # withdrawn is a close of an open card
    session.flush()
    _decide_system(
        session,
        card,
        status=suggestions_service.STATUS_WITHDRAWN,
        actor_token_id=token.id if token else None,
        reason=reason,
    )


def undo_card(session: Session, card: Suggestion, *, token: ApiToken) -> Suggestion:
    """Take back a decision on a split_backing card (write scope, checked by
    the caller): an accepted card's merge is unmerged exactly, which rejects
    the card so nothing settles that pair again; a rejected card is opened
    again when its entry and rows still fit."""
    before = {"status": card.status}
    if card.status == suggestions_service.STATUS_ACCEPTED:
        record = _merge_of_card(session, card)
        if record is None:
            raise suggestions_service.SuggestionError(
                "these rows are no longer matched to that split entry; nothing to undo"
            )
        try:
            merges.unmerge(session, merge_id=record.id, token=token, reason=merges.REASON_UNDO)
        except merges.MergeError as exc:
            raise suggestions_service.SuggestionError(str(exc)) from exc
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
                "these rows no longer fit that split entry; nothing to undo"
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


def offered(session: Session) -> tuple[set[uuid.UUID], set[tuple[uuid.UUID, int]]]:
    """The rows and the entries (split head, line index) open one-to-one
    cards offer: Needs attention's merge item leaves them to the card."""
    rows: set[uuid.UUID] = set()
    entries: set[tuple[uuid.UUID, int]] = set()
    for card in session.execute(
        select(Suggestion).where(
            Suggestion.kind == KIND, Suggestion.status == suggestions_service.STATUS_OPEN
        )
    ).scalars():
        found = resolve(session, card)
        if found is None:
            continue
        rows.update(r.id for r in found.rows)
        entries.add(found.entry.key)
    return rows, entries


# ---------------------------------------------------------------------------
# Done for you, and the split editor's line states
# ---------------------------------------------------------------------------


def list_attached_automatically(
    session: Session, *, days: int = LISTED_DAYS, account_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """What the automatic step settled in the last ``days`` days and still
    stands, newest first: Done for you lists it beside what schedules'
    rules confirmed, with Undo (``POST /suggestions/{id}/undo``)."""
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
        record = _merge_of_card(session, card)
        if record is None:
            continue
        rows = merges.record_rows(session, record)
        if not rows:
            continue
        head_id = bank_lineage.current_rows(session, [record.entries[0].split_root])[
            record.entries[0].split_root
        ]
        draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
        account = session.get(Account, card.subject_account_id) if card.subject_account_id else None
        items.append(
            {
                "suggestion_id": card.id,
                "merge_id": record.id,
                "split_transaction_id": head_id,
                "label": draft.payee or draft.split_account,
                "account_id": card.subject_account_id,
                "account_name": account.name if account is not None else draft.account,
                "line_target": draft.line_target,
                "split_date": draft.split_date,
                "posted_date": rows[0].date,
                "posted_amount": sum((_leg(r, record.account_id) for r in rows), Decimal(0)),
                "rows": len(rows),
                "decided_at": card.decided_at,
            }
        )
    return items


def attached_automatically_count(
    session: Session, *, days: int = LISTED_DAYS, account_id: uuid.UUID | None = None
) -> int:
    return len(list_attached_automatically(session, days=days, account_id=account_id))


def line_states(session: Session, head: Transaction) -> dict[tuple[str, Decimal], dict[str, Any]]:
    """(line target, amount) -> what the split editor shows beside an
    ``[Account]`` line beyond its rows: ``backed_automatically`` ({at,
    suggestion_id}) when the automatic step settled it, ``suggestion_id``
    when an open card waits for it."""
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
    for card in cards:
        draft = suggestions_service.SplitBackingDraft.model_validate(card.draft)
        key = (draft.line_target, core.quantize(draft.line_amount))
        state = states.setdefault(key, {})
        if card.status == suggestions_service.STATUS_OPEN:
            state.setdefault("suggestion_id", card.id)
        elif (
            card.source == suggestions_service.SOURCE_AUTOMATIC
            and _merge_of_card(session, card) is not None
        ):
            state["backed_automatically"] = {"at": card.decided_at, "suggestion_id": card.id}
    return states


def unbacked_waiting(
    session: Session, txs: list[Transaction], page: "merges.PageReads | None" = None
) -> set[uuid.UUID]:
    """The splits among ``txs`` (a register page) with a waiting entry dated
    more than ``ROW_WINDOW_BEFORE_DAYS`` ago: the register's "no matching
    row yet" badge. An entry on an account with no feed is never badged."""
    cutoff = clock.ledger_today() - timedelta(days=ROW_WINDOW_BEFORE_DAYS)
    candidates = [
        t
        for t in txs
        if t.split_account_id is not None
        and t.status in matching.MATCHABLE_STATUSES
        and merges._written_split(t)
        and t.date < cutoff
        and any(
            not p.account.is_virtual
            and p.account_id != t.split_account_id
            and p.account.connection_id is not None
            for p in t.postings
        )
    ]
    out: set[uuid.UUID] = set()
    page = page if page is not None else merges.PageReads(session)
    page.prefetch(candidates)
    for t in candidates:
        for entry in page.entries(t):
            cover = page.coverage(entry.account)
            if merges.is_waiting(entry, cover):
                out.add(t.id)
                break
    return out


# ---------------------------------------------------------------------------
# The upgrade's conversion (A9)
# ---------------------------------------------------------------------------


def was_automatic(
    session: Session, head: Transaction, line: dict[str, Any], rows: list[Transaction]
) -> bool:
    """Whether the old automatic step attached these rows: an accepted
    split_backing card of source ``automatic`` names them."""
    names = {str(r.id) for r in rows}
    for card in session.execute(
        select(Suggestion).where(
            Suggestion.kind == KIND,
            Suggestion.status == suggestions_service.STATUS_ACCEPTED,
            Suggestion.source == suggestions_service.SOURCE_AUTOMATIC,
            Suggestion.subject_account_id == uuid.UUID(str(line["account_id"])),
        )
    ).scalars():
        drafted = {str(r.get("id")) for r in (card.draft or {}).get("rows") or []}
        if drafted & names:
            return True
    return False


def convert_card(
    session: Session,
    head: Transaction,
    line: dict[str, Any],
    rows: list[Transaction],
    merge_id: uuid.UUID,
) -> None:
    """An accepted card of the old model that named these rows now records
    the merge that replaced the attach, so its Undo unmerges."""
    names = {str(r.id) for r in rows}
    for card in session.execute(
        select(Suggestion).where(
            Suggestion.kind == KIND,
            Suggestion.status == suggestions_service.STATUS_ACCEPTED,
            Suggestion.subject_account_id == uuid.UUID(str(line["account_id"])),
        )
    ).scalars():
        drafted = {str(r.get("id")) for r in (card.draft or {}).get("rows") or []}
        if not drafted & names:
            continue
        card.draft = {**card.draft, "merge_id": str(merge_id)}
        record = session.get(Merge, merge_id)
        if record is not None:
            record.suggestion_id = card.id
    session.flush()
