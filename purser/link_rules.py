"""Link two rows and, with the same click, link their like automatically
from now on (issue #1228, DESIGN decision 241).

Every action that links two existing rows — a transfer confirm (a pair, or a
bank row joining a transfer's waiting side), a ``transfer_pair`` card's
accept, a ``split_backing`` card's accept and a merge of split entries —
offers the ``transfer_link`` rule that would do it again:

- :func:`draft` writes that rule from the rows being linked: their two
  accounts, the payee (a stem as a prefix, decision 236), the window the
  pair needed, and the linked pair's date as its start;
- :func:`preview` says whether the pattern repeats — decision 234's test,
  the checkbox's default — and how many pairs the rule would link now;
- :func:`apply`, after the link, creates the rule active when the person
  asked (``create_rule``), going forward from the pair's date, or (with
  ``link_earlier`` and the confirmed count) over all history, making those
  links at once; without it, it says whether the pattern repeats, so an
  agent can ask.

Nothing here files a suggestion: the ``transfer_link`` card is retired.
"""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import appsettings, clock, matching, merges
from purser import lineage as bank_lineage
from purser import rules as rules_service
from purser.core import matching as core_matching
from purser.core import rules as core_rules
from purser.ledger import LedgerError
from purser.models import (
    ApiToken,
    Merge,
    MergeEntry,
    Payee,
    Posting,
    Rule,
    Schedule,
    Transaction,
)


@dataclass(frozen=True)
class LinkDraft:
    """The transfer_link rule a link would make (decision 241)."""

    pair_account_a: uuid.UUID  # the paying side's account
    pair_account_b: uuid.UUID
    payee_root: uuid.UUID | None  # a payee scope (alias root); None with a prefix
    alias_root: uuid.UUID | None  # the payee's alias root, a prefix draft's too
    payee_name: str | None  # the payee's own name, the prefix test's text
    prefix: str | None  # a payee stem (decision 236)
    start: date  # the linked pair's date
    window_days: int | None  # None: the household's transfer window
    ids: frozenset[uuid.UUID]  # the rows (and the waiting transfer) being linked

    @property
    def scoped(self) -> bool:
        return self.payee_root is not None or self.prefix is not None

    @property
    def accounts(self) -> frozenset[uuid.UUID]:
        return frozenset({self.pair_account_a, self.pair_account_b})

    def fields(self, *, effective_from: date | None) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "type": rules_service.TYPE_TRANSFER_LINK,
            "pair_account_a": self.pair_account_a,
            "pair_account_b": self.pair_account_b,
            "payee_scope_id": None,
            "match_field": None,
            "match_mode": None,
            "match_text": None,
            "amount_exact": None,
            "window_days": self.window_days,
            "effective_from": effective_from,
        }
        if self.prefix is not None:
            fields.update(
                match_field=core_rules.MatchField.PAYEE.value,
                match_mode=core_rules.MatchMode.PREFIX.value,
                match_text=self.prefix,
            )
        elif self.payee_root is not None:
            fields["payee_scope_id"] = self.payee_root
        return fields

    def declared(
        self, session: Session, *, effective_from: date | None
    ) -> rules_service.DeclaredPair:
        return rules_service.DeclaredPair(
            rule_id=uuid.uuid4(),  # a stand-in id: nothing is created
            accounts=self.accounts,
            amount_exact=None,
            effective_from=effective_from,
            window_days=rules_service.effective_window_days(self.window_days),
            payees=rules_service.payee_scope_group(session, self.payee_root),
            prefix=self.prefix,
        )

    def sentence(self, session: Session, *, effective_from: date | None) -> str:
        return rules_service.transfer_sentence(
            session,
            pair_account_a=self.pair_account_a,
            pair_account_b=self.pair_account_b,
            payee_scope_id=self.payee_root,
            prefix=self.prefix,
            window_days=self.window_days,
            effective_from=effective_from,
        )


def _real_legs(tx: Transaction) -> list[Posting]:
    return [p for p in tx.postings if not p.account.is_virtual]


def _load(session: Session, ids: list[uuid.UUID]) -> list[Transaction]:
    heads = bank_lineage.current_rows(session, ids)
    rows = session.scalars(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(Transaction.id.in_([heads[i] for i in ids]))
    ).all()
    by_id = {r.id: r for r in rows}
    return [by_id[heads[i]] for i in ids if heads[i] in by_id]


def draft(session: Session, ids: list[uuid.UUID]) -> LinkDraft | None:
    """The rule a link of ``ids`` would make, or None when no rule can link
    that shape: a split loan payment's unequal legs, rows on one account,
    split entries from more than one account or to more than one."""
    from purser import transfers

    txs = _load(session, ids)
    if len(txs) != len(set(ids)) or len(txs) < 2:
        return None
    splits = [t for t in txs if t.split_account_id is not None]
    rows = [t for t in txs if t.split_account_id is None]
    if splits:
        # One entry and one row only: several entries or rows for one link
        # are never settled on their own (decision 185), so no rule offers it.
        if len(splits) != 1 or len(rows) != 1:
            return None
        own = {s.split_account_id for s in splits}
        dest = {legs[0].account_id for r in rows if len(legs := _real_legs(r)) == 1}
        if len(dest) != 1 or len(dest | own) != 2:
            return None
        (a,), (b,) = own, dest
        assert a is not None
        splits.sort(key=lambda t: (t.date, t.created_at, t.id))
        # The split's payee, the one the person entered and sees, else the
        # bank row's.
        sources = [*splits, *rows]
        gap = max(abs((r.date - s.date).days) for s in splits for r in rows)
    else:
        if len(txs) != 2:
            return None
        x, y = txs
        if transfers.is_transfer_shaped(x) != transfers.is_transfer_shaped(y):
            # A bank row and a transfer waiting for its other side (196).
            transfer, row = (x, y) if transfers.is_transfer_shaped(x) else (y, x)
            row_legs = _real_legs(row)
            if len(row_legs) != 1:
                return None
            leg = row_legs[0]
            other = [p.account_id for p in _real_legs(transfer) if p.account_id != leg.account_id]
            if len(other) != 1:
                return None
            if Decimal(leg.amount) > 0:
                (a,), b = other, leg.account_id
                outgoing, incoming = transfer, row
            else:
                a, (b,) = leg.account_id, other
                outgoing, incoming = row, transfer
        else:
            legs_x, legs_y = _real_legs(x), _real_legs(y)
            if len(legs_x) != 1 or len(legs_y) != 1:
                return None
            lx, ly = legs_x[0], legs_y[0]
            if Decimal(lx.amount) != -Decimal(ly.amount) or lx.account_id == ly.account_id:
                return None
            if Decimal(lx.amount) < 0:
                outgoing, a, incoming, b = x, lx.account_id, y, ly.account_id
            else:
                outgoing, a, incoming, b = y, ly.account_id, x, lx.account_id
        # A bank row's payee is the text that recurs; a hand-entered side's
        # is the person's own word for it. Between two bank rows, the
        # outgoing one's, as decision 67 read it.
        banked = matching.bank_line_ids(session, [outgoing, incoming])
        ordered = [outgoing, incoming]
        sources = [t for t in ordered if t.id in banked] + [
            t for t in ordered if t.id not in banked
        ]
        gap = abs((x.date - y.date).days)
    payee_id = next((t.payee_id for t in sources if t.payee_id is not None), None)
    root: uuid.UUID | None = None
    alias: uuid.UUID | None = None
    name: str | None = None
    prefix: str | None = None
    if payee_id is not None:
        own_payee = session.get(Payee, payee_id)
        alias = root = rules_service.resolve_payee_id(session, payee_id)
        name = own_payee.name if own_payee is not None else None
        prefix = core_rules.payee_stem(name) if name else None
        if prefix is not None:
            root = None
    household = appsettings.transfer_window_days()
    window = min(gap, core_matching.TRANSFER_WINDOW_MAX_DAYS) if gap > household else None
    return LinkDraft(
        pair_account_a=a,
        pair_account_b=b,
        payee_root=root,
        alias_root=alias,
        payee_name=name,
        prefix=prefix,
        start=min(t.date for t in txs),
        window_days=window,
        ids=frozenset(t.id for t in txs),
    )


# --------------------------------------------------------------------------
# Whether the pattern repeats (decision 234's test, the checkbox's default)
# --------------------------------------------------------------------------


def _lookback_start() -> date:
    """The first day an earlier link must fall on: the schedule detector's
    lookback, so "seen recently" means the same for a schedule and a rule."""
    from purser.schedules import DETECTION_LOOKBACK_DAYS

    return clock.ledger_today() - timedelta(days=DETECTION_LOOKBACK_DAYS)


def _pair_clause(column_a: Any, column_b: Any, a: uuid.UUID, b: uuid.UUID) -> Any:
    return or_(and_(column_a == a, column_b == b), and_(column_a == b, column_b == a))


def _schedule_covers(session: Session, a: uuid.UUID, b: uuid.UUID) -> bool:
    """An active transfer schedule between the pair, either direction, links
    its payments as they arrive (decision 65), so a rule adds nothing
    (decision 234). Paused and ended ones do not count."""
    return (
        session.execute(
            select(Schedule.id)
            .where(
                Schedule.status == "active",
                _pair_clause(Schedule.account_id, Schedule.counterparty_account_id, a, b),
            )
            .limit(1)
        ).first()
        is not None
    )


def _leg_on(account_id: uuid.UUID) -> Any:
    leg = aliased(Posting)
    return (
        select(leg.id)
        .where(leg.transaction_id == Transaction.id, leg.account_id == account_id)
        .exists()
    )


def _payees(session: Session, d: LinkDraft) -> frozenset[uuid.UUID] | None:
    """The payees the drafted rule covers: the scope's alias group, or every
    payee on the pair's accounts (any row, a merged transfer's voided rows
    too) whose name starts with the stem; None for a whole-pair draft."""
    if d.prefix is not None:
        return rules_service.prefix_payees(session, d.accounts, d.prefix, live=False)
    return rules_service.payee_scope_group(session, d.payee_root)


def _linked_before(
    session: Session, d: LinkDraft, payees: frozenset[uuid.UUID], exclude: frozenset[uuid.UUID]
) -> int:
    """The pair's other links with the payee within the lookback: live
    transfers between the two accounts carrying it (on the transfer itself
    or a row voided into it), and settled split entries between them whose
    split carries it. The link being made, and a transfer one of its rows
    joins, are not among them."""
    since = _lookback_start()
    a, b = d.pair_account_a, d.pair_account_b
    original = aliased(Transaction)
    carried = (
        select(original.id)
        .where(
            original.superseded_by == Transaction.id,
            original.status == "void",
            original.payee_id.in_(payees),
        )
        .exists()
    )
    transfers = session.scalar(
        select(func.count(Transaction.id)).where(
            *rules_service._live_conditions(),
            Transaction.id.not_in(exclude),
            # A split with an entry on the other account is waiting, not
            # linked; a settled one counts through its merge below.
            Transaction.split_account_id.is_(None),
            Transaction.date >= since,
            _leg_on(a),
            _leg_on(b),
            or_(Transaction.payee_id.in_(payees), carried),
        )
    )
    split_root = aliased(Transaction)
    root_leg = aliased(Posting)
    settled = session.scalar(
        select(func.count(func.distinct(Merge.id)))
        .join(MergeEntry, MergeEntry.merge_id == Merge.id)
        .join(split_root, split_root.id == MergeEntry.split_root)
        .join(root_leg, root_leg.transaction_id == split_root.id)
        .where(
            Merge.kind == "feed_rows",
            Merge.unmerged_at.is_(None),
            Merge.account_id.in_((a, b)),
            root_leg.account_id.in_((a, b)),
            root_leg.account_id != Merge.account_id,
            split_root.payee_id.in_(payees),
            split_root.date >= since,
            split_root.id.not_in(exclude),
        )
    )
    return int(transfers or 0) + int(settled or 0)


@dataclass(frozen=True)
class Gate:
    repeats: bool
    linked_before: int
    would_link: int | None  # None: not counted (a whole-pair draft, unasked)


def _gate(
    session: Session,
    d: LinkDraft,
    *,
    exclude: frozenset[uuid.UUID],
    covering: Rule | None,
    counts: bool,
) -> Gate:
    """Decision 234's test for the drafted rule: it would link another pair
    now (the projection with its start unset), or the payee was on another
    link of the pair within the lookback — and no rule or active transfer
    schedule already covers the pair. A whole-pair draft never repeats: one
    link is no claim about every payee (decision 67); its count is taken
    only when asked."""
    payees = _payees(session, d) if d.scoped else None
    would: int | None = None
    if covering is None and (d.scoped or counts):
        would = rules_service.project_draft(
            session, d.declared(session, effective_from=None), seeds=payees, exclude=exclude
        )
    before = _linked_before(session, d, payees, exclude) if payees is not None else 0
    repeats = (
        d.scoped
        and covering is None
        and not _schedule_covers(session, d.pair_account_a, d.pair_account_b)
        and (bool(would) or before > 0)
    )
    return Gate(repeats=repeats, linked_before=before, would_link=would)


def _covering(session: Session, d: LinkDraft) -> Rule | None:
    # The alias root even for a prefix draft: a rule scoped to the payee's
    # alias group covers it too (no second rule).
    return rules_service.covering_rule(
        session, d.pair_account_a, d.pair_account_b, d.alias_root, d.payee_name
    )


def _rule_summary(session: Session, rule: Rule) -> dict[str, Any]:
    return {
        "id": str(rule.id),
        "state": rule.state,
        "sentence": rules_service.rule_sentence(session, rule),
    }


def preview(session: Session, ids: list[uuid.UUID], *, counts: bool = False) -> dict[str, Any]:
    """What the checkbox shows before the click (decision 241): the drafted
    rule (a sentence and its fields), a rule that already covers the pair
    (any state but deleted, its window not compared), whether the pattern
    repeats (the default) and why, and ``earlier`` — N, the links the rule
    would make now with its start unset (the rows being linked left out,
    later pairs included) — and ``later``, those from the pair's date on,
    which the ordinary pass links once the rule exists. A whole-pair draft
    is counted only when ``counts``."""
    d = draft(session, ids)
    if d is None:
        return {
            "rule": None,
            "covered_by": None,
            "repeats": False,
            "reason": {"linked_before": 0, "would_link": 0},
            "start": None,
            "earlier": None,
            "later": None,
            "automatic": appsettings.matches_on_its_own(),
        }
    covering = _covering(session, d)
    gate = _gate(session, d, exclude=d.ids, covering=covering, counts=counts)
    later: int | None = None
    if gate.would_link is not None:
        later = (
            rules_service.project_draft(
                session,
                d.declared(session, effective_from=d.start),
                seeds=_payees(session, d) if d.scoped else None,
                exclude=d.ids,
            )
            if gate.would_link
            else 0
        )
    return {
        "rule": {
            "sentence": d.sentence(session, effective_from=d.start),
            "fields": d.fields(effective_from=d.start),
        },
        "covered_by": _rule_summary(session, covering) if covering is not None else None,
        "repeats": gate.repeats,
        "reason": {"linked_before": gate.linked_before, "would_link": gate.would_link or 0},
        "start": d.start,
        "earlier": gate.would_link,
        "later": later,
        "automatic": appsettings.matches_on_its_own(),
    }


# --------------------------------------------------------------------------
# After the link
# --------------------------------------------------------------------------


@dataclass
class LinkOutcome:
    """What a link answers about its rule (decision 241)."""

    rule: Rule | None = None
    linked_by_rule: int = 0
    covered_by: Rule | None = None
    repeats: bool = False
    sentence: str | None = None

    def fields(self, session: Session) -> dict[str, Any]:
        out: dict[str, Any] = {"repeats": self.repeats}
        if self.rule is not None:
            out["rule_id"] = str(self.rule.id)
            out["linked_by_rule"] = self.linked_by_rule
        if self.sentence is not None:
            out["rule"] = self.sentence
        if self.covered_by is not None:
            out["covered_by"] = _rule_summary(session, self.covered_by)
        return out


def check_flags(*, create_rule: bool, link_earlier: bool) -> None:
    if link_earlier and not create_rule:
        raise LedgerError("link_earlier goes with create_rule: it starts the new rule earlier")


def apply(
    session: Session,
    d: LinkDraft | None,
    *,
    linked: dict[str, str],
    token: ApiToken,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
) -> LinkOutcome:
    """After the link ``d`` was drafted for (``linked`` names what it made:
    ``transaction_id`` or ``merge_id``, recorded on the rule's audit row).

    With ``create_rule`` the rule is created active from the pair's date —
    unless a rule already covers the pair (no second one) — or, with
    ``link_earlier``, over all history once ``confirm_links`` is the count
    it would link now; those links are made at once. Refused (the caller's
    transaction, the link included, rolled back) when the count differs.
    Without it, whether the pattern repeats and the rule's sentence."""
    check_flags(create_rule=create_rule, link_earlier=link_earlier)
    if d is None:
        if create_rule:
            raise LedgerError(
                "no rule can link these rows again: a rule links one pair (two rows, or one "
                "split entry and one row) of exactly opposite amounts on two accounts"
            )
        return LinkOutcome()
    covering = _covering(session, d)
    if not create_rule:
        gate = _gate(
            session,
            d,
            exclude=d.ids | {uuid.UUID(v) for v in linked.values()},
            covering=covering,
            counts=False,
        )
        return LinkOutcome(
            repeats=gate.repeats,
            sentence=d.sentence(session, effective_from=d.start) if gate.repeats else None,
            covered_by=covering,
        )
    if covering is not None:
        return LinkOutcome(covered_by=covering)
    earlier = 0
    if link_earlier:
        earlier = rules_service.project_draft(
            session,
            d.declared(session, effective_from=None),
            seeds=_payees(session, d) if d.scoped else None,
        )
        if earlier and confirm_links != earlier:
            raise LedgerError(
                f"linking the earlier pairs too would link {earlier} pair(s) now; re-send with "
                f"confirm_links={earlier} to proceed"
            )
    try:
        rule = rules_service.create(
            session,
            fields=d.fields(effective_from=None if link_earlier else d.start),
            token=token,
            activate=True,
            from_link={**linked, "confirmed_links": earlier},
        )
    except rules_service.RuleError as exc:
        raise LedgerError(str(exc)) from exc
    made = rules_service.link_now(session, rule) if earlier else 0
    return LinkOutcome(
        rule=rule, linked_by_rule=made, sentence=rules_service.rule_sentence(session, rule)
    )


def merge(
    session: Session,
    *,
    entries: list[merges.EntryRef],
    row_ids: list[uuid.UUID],
    account_ref: str | None,
    token: ApiToken,
    dry_run: bool = False,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
) -> "tuple[dict[str, Any], LinkOutcome | None]":
    """``merges.merge`` by a person or an agent, and the rule it offers
    (decision 241): split entries settled by their bank rows are a link like
    a transfer's. A dry run answers no rule."""
    check_flags(create_rule=create_rule, link_earlier=link_earlier)
    # One entry and one row only (decision 185): two entries of one split
    # with one row are a combination too, never settled on their own.
    d = (
        draft(session, [entries[0].transaction_id, row_ids[0]])
        if not dry_run and len(entries) == 1 and len(row_ids) == 1
        else None
    )
    result = merges.merge(
        session,
        entries=entries,
        row_ids=row_ids,
        account_ref=account_ref,
        token=token,
        dry_run=dry_run,
    )
    if dry_run:
        return result, None
    outcome = apply(
        session,
        d,
        linked={"merge_id": str(result["merge_id"])},
        token=token,
        create_rule=create_rule,
        link_earlier=link_earlier,
        confirm_links=confirm_links,
    )
    return result, outcome
