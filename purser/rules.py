"""Deterministic rule engine — loading, evaluation, application (issue #174,
DESIGN decision 46).

The *predicate* lives in ``purser.core.rules`` (pure, mypy --strict). This
module is the service layer around it: it loads the active set, decrypts the
narrative columns once per pass, evaluates in order, and applies the action.

Two invariants worth stating up front, because both are structural rather
than conventional:

- **A draft never executes.** ``load_active`` is the only loader and filters
  ``state='active'``. A rule is a draft unless its creator asks for
  ``activate`` (#436), so an agent acting on its own initiative authors
  rules that do not run until the user activates them.
- **Rules run strictly AFTER content hashing.** The importer hashes, dedups,
  then shapes. So activating, editing or deleting a rule can never re-import
  history or disturb ``_current_pending_hashes`` (decision 43's hash-on-raw
  guarantee).
"""

import uuid
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from datetime import date as date_type
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, or_, select, tuple_
from sqlalchemy.orm import Session, selectinload

from purser import appsettings, audit, crypto, hand_entries, voids
from purser import tags as tags_service
from purser.core import ledger as core_ledger
from purser.core import matching as core_matching
from purser.core import rules as core_rules
from purser.logging import get_logger
from purser.models import Account, ApiToken, Payee, Posting, Rule, Tag, Transaction

if TYPE_CHECKING:
    from purser.transfers import PlannedAbsorb, PlannedMerge

log = get_logger(__name__)

TYPE_CATEGORIZE = "categorize"
TYPE_RENAME = "rename"
TYPE_TRANSFER_LINK = "transfer_link"
TYPES = (TYPE_CATEGORIZE, TYPE_RENAME, TYPE_TRANSFER_LINK)

STATE_DRAFT = "draft"
STATE_ACTIVE = "active"
STATE_DISABLED = "disabled"
STATE_ARCHIVED = "archived"

# A payee alias chain should be one hop in practice; the bound stops a cycle
# the DB CHECK cannot see (it only rejects direct self-reference) from
# spinning a read forever.
_MAX_ALIAS_DEPTH = 10


@dataclass(frozen=True)
class LoadedRule:
    """One active rule with its narrative columns already decrypted."""

    id: uuid.UUID
    type: str
    priority: int
    predicate: core_rules.Predicate
    category_id: uuid.UUID | None
    payee_name: str | None
    pair: frozenset[uuid.UUID] | None
    amount_exact: Decimal | None
    effective_from: date_type | None
    window_days: int | None = None  # transfer_link only; None = the global window
    # transfer_link only (decision 67): the scope payee's alias group, resolved
    # at load time; None = the whole pair.
    payee_scope: frozenset[uuid.UUID] | None = None
    # categorize only: the target is a real account (the ``[account]``
    # transfer sugar), which the categorize pass converts; import-time
    # shaping leaves the row uncategorized for it (#1091).
    category_is_account: bool = False
    # rename only: the tags it adds (#1728).
    tag_ids: tuple[uuid.UUID, ...] = ()


def payee_scope_group(session: Session, payee_id: uuid.UUID | None) -> frozenset[uuid.UUID] | None:
    """The payee ids a transfer_link rule's ``payee_scope_id`` covers: its
    whole ALIAS GROUP, resolved now rather than when the rule was written —
    so a rename whose apply-history aliases the payee (or aliases other
    descriptors onto it) keeps the rule in scope instead of silently
    disabling it, the failure that sank #253's exact-``payee_id`` memory
    (decision 67)."""
    if payee_id is None:
        return None
    return frozenset(alias_group(session, payee_id))


def _predicate_of(row: Rule) -> core_rules.Predicate:
    return core_rules.Predicate(
        account_ids=(
            frozenset(str(a) for a in row.account_ids) if row.account_ids is not None else None
        ),
        match_field=core_rules.MatchField(row.match_field) if row.match_field else None,
        match_mode=core_rules.MatchMode(row.match_mode) if row.match_mode else None,
        match_text=row.match_text,
        amount_exact=row.amount_exact,
        amount_min=row.amount_min,
        amount_max=row.amount_max,
        direction=core_rules.Direction(row.direction) if row.direction else None,
        effective_from=row.effective_from,
    )


def load_active(session: Session) -> list[LoadedRule]:
    """The active set in evaluation order: (priority, created_at, id).

    THE only loader. Draft, disabled and archived rules are filtered here, so
    no caller can accidentally execute one. Decryption happens once per pass —
    rules number in the tens, and `prefix`/`contains` need the plaintext.
    """
    rows = list(
        session.execute(
            select(Rule)
            .options(selectinload(Rule.tags))
            .where(Rule.state == STATE_ACTIVE)
            .order_by(Rule.priority, Rule.created_at, Rule.id)
        ).scalars()
    )
    targets = {row.category_id for row in rows if row.category_id is not None}
    real_targets = (
        set(
            session.execute(
                select(Account.id).where(Account.id.in_(targets), Account.is_virtual.is_(False))
            ).scalars()
        )
        if targets
        else set()
    )
    loaded: list[LoadedRule] = []
    for row in rows:
        pair: frozenset[uuid.UUID] | None = None
        if row.pair_account_a is not None and row.pair_account_b is not None:
            pair = frozenset({row.pair_account_a, row.pair_account_b})
        loaded.append(
            LoadedRule(
                id=row.id,
                type=row.type,
                priority=row.priority,
                predicate=_predicate_of(row),
                category_id=row.category_id,
                payee_name=row.payee_name,
                pair=pair,
                amount_exact=row.amount_exact,
                effective_from=row.effective_from,
                window_days=row.window_days,
                payee_scope=payee_scope_group(session, row.payee_scope_id),
                category_is_account=row.category_id in real_targets,
                tag_ids=tuple(tag.id for tag in row.tags),
            )
        )
    return loaded


def first_match(
    rules: list[LoadedRule], type_: str, candidate: core_rules.Candidate
) -> LoadedRule | None:
    """First match wins, in the loaded order.

    Priority, not most-specific-wins: specificity would be a second, hidden
    ranking function whose meaning shifts when an unrelated predicate field is
    edited, and "why did this rule win" has to be answerable by pointing at
    one row.
    """
    for rule in rules:
        if rule.type != type_:
            continue
        if core_rules.matches(rule.predicate, candidate):
            return rule
    return None


# --------------------------------------------------------------------------
# transfer_link — consulted by transfers.auto_link_pass
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DeclaredPair:
    rule_id: uuid.UUID
    accounts: frozenset[uuid.UUID]
    amount_exact: Decimal | None
    effective_from: date_type | None
    window_days: int  # effective: the rule's own window, else the global one
    # The scope payee's alias group (decision 67): a pair is covered only when
    # either leg's payee is in it. None = the whole pair.
    payees: frozenset[uuid.UUID] | None = None
    # Or, instead, a payee prefix (decision 236): a pair is covered only when
    # either leg's own payee name starts with it. Never set with ``payees``.
    prefix: str | None = None


def effective_window_days(window_days: int | None) -> int:
    """A transfer_link rule's date window: its own ``window_days``, or the
    household's transfer window when it sets none (decisions 66, 195)."""
    return appsettings.transfer_window_days() if window_days is None else window_days


def validate_window_days(window_days: object, *, rule_type: str | None) -> None:
    """The one check every boundary shares (REST, MCP, service): a whole
    number of days within 0..TRANSFER_WINDOW_MAX_DAYS, on a transfer_link
    rule only. ``rule_type=None`` skips the type test (a pair preview has no
    rule yet). The DB CHECK ``rules_window_shape`` is the backstop."""
    if window_days is None:
        return
    # bool is an int subclass; True is not "one day".
    if isinstance(window_days, bool) or not isinstance(window_days, int):
        raise RuleError("window_days must be a whole number of days")
    if rule_type is not None and rule_type != TYPE_TRANSFER_LINK:
        raise RuleError("window_days applies only to transfer_link rules")
    if not 0 <= window_days <= core_matching.TRANSFER_WINDOW_MAX_DAYS:
        raise RuleError(
            f"window_days must be between 0 and {core_matching.TRANSFER_WINDOW_MAX_DAYS}"
        )


def declared_pairs(rules: list[LoadedRule]) -> list[DeclaredPair]:
    """transfer_link rules are UNORDERED — they carry no conflicting action,
    so a pair is covered if *any* active rule covers it (set union)."""
    return [
        DeclaredPair(
            rule_id=r.id,
            accounts=r.pair,
            amount_exact=r.amount_exact,
            effective_from=r.effective_from,
            window_days=effective_window_days(r.window_days),
            payees=r.payee_scope,
            prefix=r.predicate.match_text,
        )
        for r in rules
        if r.type == TYPE_TRANSFER_LINK and r.pair is not None
    ]


def _payee_covered(pair: DeclaredPair, legs: tuple[Transaction | None, ...]) -> bool:
    """Whether the declaration's payee condition holds for these legs: none
    (the whole pair); a leg's payee in the scope's alias group (decision 67);
    or a leg's own payee name starting with the prefix (decision 236). A leg
    with no payee, or no leg given, covers nothing."""
    if pair.prefix is not None:
        return any(
            leg is not None
            and leg.payee is not None
            and core_rules.payee_prefix_matches(pair.prefix, leg.payee.name)
            for leg in legs
        )
    if pair.payees is not None:
        return any(leg is not None and leg.payee_id in pair.payees for leg in legs)
    return True


def _covering(
    pairs: list[DeclaredPair],
    account_a: uuid.UUID,
    account_b: uuid.UUID,
    amount: Decimal,
    when: date_type,
    legs: Iterable[Transaction | None],
) -> list[DeclaredPair]:
    """Declarations covering this account pair, amount, date and payees —
    every condition except the window. ``amount`` is compared on abs(), a pair
    being inherently ±; ``when`` is the outgoing (or absorbed) row's date;
    ``legs`` are the two rows (a bank row and the waiting transfer, for an
    absorb), whose payees a scoped declaration reads (:func:`_payee_covered`).
    A name is read only when a prefix declaration covers the accounts."""
    wanted = frozenset({account_a, account_b})
    rows = tuple(legs)
    return [
        pair
        for pair in pairs
        if pair.accounts == wanted
        and (pair.effective_from is None or when >= pair.effective_from)
        and (pair.amount_exact is None or abs(amount) == abs(pair.amount_exact))
        and _payee_covered(pair, rows)
    ]


def pair_declared(
    pairs: list[DeclaredPair],
    account_a: uuid.UUID,
    account_b: uuid.UUID,
    amount: Decimal,
    when: date_type,
    *,
    gap_days: int,
    legs: Iterable[Transaction | None] = (),
) -> uuid.UUID | None:
    """The first rule declaring this account pair for legs ``gap_days`` apart,
    or None.

    Replaces ONLY the name-signal test in ``auto_link_pass``, plus — for its
    own pair — the date window (decision 66): a rule vouches for a gap up to
    its ``window_days``, and a payee-scoped rule only for legs carrying its
    payee or an alias (decision 67), a prefix rule only for legs whose payee
    name starts with its prefix (decision 236); with no ``legs`` neither
    covers anything.
    Every other condition — exact opposite amount, posted-only,
    cross-account, and unlink suppression — still applies and is checked by
    the caller (DESIGN §5).
    """
    for pair in _covering(pairs, account_a, account_b, amount, when, legs):
        if gap_days <= pair.window_days:
            return pair.rule_id
    return None


def declared_window(
    pairs: list[DeclaredPair],
    account_a: uuid.UUID,
    account_b: uuid.UUID,
    amount: Decimal,
    when: date_type,
    *,
    legs: Iterable[Transaction | None] = (),
) -> int | None:
    """The widest window any declaration grants this pair, or None when no
    rule declares it — the set union, applied to windows."""
    windows = [p.window_days for p in _covering(pairs, account_a, account_b, amount, when, legs)]
    return max(windows) if windows else None


# --------------------------------------------------------------------------
# Import-time shaping: rename -> categorize, before payee memory
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Shaped:
    """What the rule pass decided about a row about to be created."""

    payee_name: str | None
    category_id: uuid.UUID | None
    applied: list[uuid.UUID]
    categorize_rule_id: uuid.UUID | None = None  # the categorize rule among ``applied``
    rename_rule_id: uuid.UUID | None = None  # the one that named the payee
    tagged_by: tuple[LoadedRule, ...] = ()  # each that adds tags (#1728)
    # An ``[account]`` rule claimed the row: it is born uncategorized for the
    # categorize pass, payee memory left out (#1091).
    for_the_pass: bool = False

    def without_category(self, *, for_the_pass: bool) -> "Shaped":
        """The same row with the categorize rule's answer left out."""
        return replace(
            self,
            category_id=None,
            applied=[rule for rule in self.applied if rule != self.categorize_rule_id],
            categorize_rule_id=None,
            for_the_pass=for_the_pass,
        )


def shape_new_row(
    rules: list[LoadedRule],
    *,
    account_id: uuid.UUID,
    amount: Decimal,
    when: date_type,
    payee_name: str | None,
    description: str | None,
) -> Shaped:
    """Apply rename then categorize to a row that has not been created yet.

    Order is load-bearing in both directions. Rename runs FIRST so the
    friendly payee is what ``category_for_new_row`` looks memory up on —
    several raw descriptors renamed onto one payee share one memory, since
    ``payee_memory`` reads the rows of the payee's alias group. And
    the whole pass runs after hashing, so identity is untouched.

    A categorize rule whose target is a real account does not shape the row
    (#1091): a new row is born flat, and turning it into a transfer is the
    categorize pass's job after the sync (``categorize._apply_category``),
    which also knows when such an answer must wait (decision 186). The row is
    born uncategorized for the pass (``for_the_pass``): payee memory does not
    answer for it, since a rule beats memory (§11).
    """
    applied: list[uuid.UUID] = []
    candidate = core_rules.Candidate(
        account_id=str(account_id),
        amount=amount,
        date=when,
        payee=payee_name,
        description=description,
    )

    received = candidate
    # One name, the first match's. A rule that only tags names nothing, so it
    # does not stand in the way of one that does.
    rename = first_match([rule for rule in rules if rule.payee_name], TYPE_RENAME, candidate)
    if rename is not None:
        payee_name = rename.payee_name
        applied.append(rename.id)
        # Re-derive the candidate: a categorize rule matching on payee must
        # see the RENAMED payee, or the two rule types disagree about what the
        # row is.
        candidate = core_rules.Candidate(
            account_id=str(account_id),
            amount=amount,
            date=when,
            payee=payee_name,
            description=description,
        )

    # Tags of every match, on the payee as the bank sent it or as it now reads.
    tagged_by = tuple(
        rule
        for rule in rules
        if rule.tag_ids
        and (
            core_rules.matches(rule.predicate, received)
            or core_rules.matches(rule.predicate, candidate)
        )
    )
    applied += [rule.id for rule in tagged_by if rule is not rename]

    category_id: uuid.UUID | None = None
    categorize_rule_id: uuid.UUID | None = None
    categorize = first_match(rules, TYPE_CATEGORIZE, candidate)
    if (
        categorize is not None
        and categorize.category_id is not None
        and not categorize.category_is_account
    ):
        category_id = categorize.category_id
        categorize_rule_id = categorize.id
        applied.append(categorize.id)

    return Shaped(
        payee_name=payee_name,
        category_id=category_id,
        applied=applied,
        categorize_rule_id=categorize_rule_id,
        rename_rule_id=rename.id if rename is not None else None,
        tagged_by=tagged_by,
        for_the_pass=categorize is not None and categorize.category_is_account,
    )


def closed_target_rules(
    session: Session, *, account_id: uuid.UUID | None = None
) -> list[tuple[Rule, Account]]:
    """The active categorize rules whose target account is closed, with that
    account, in evaluation order (#1105, decision 201). A closed account is
    read-only, so the categorize pass gives such a rule no row
    (``categorize.fits``); Needs attention lists each one until the account
    is reopened or the rule changed or paused. ``account_id`` keeps the
    rules that target that account."""
    query = (
        select(Rule, Account)
        .join(Account, Account.id == Rule.category_id)
        .where(
            Rule.state == STATE_ACTIVE,
            Rule.type == TYPE_CATEGORIZE,
            Account.closed_at.is_not(None),
        )
        .order_by(Rule.priority, Rule.created_at, Rule.id)
    )
    if account_id is not None:
        query = query.where(Account.id == account_id)
    return [(rule, account) for rule, account in session.execute(query)]


def mark_applied(session: Session, rule_ids: list[uuid.UUID]) -> None:
    """Bump ``applied_count`` / ``last_applied_at`` for rules that fired."""
    if not rule_ids:
        return
    now = datetime.now(UTC)
    for rule_id in set(rule_ids):
        row = session.get(Rule, rule_id)
        if row is not None:
            row.applied_count += 1
            row.last_applied_at = now


# --------------------------------------------------------------------------
# Payee aliasing (retroactive rename — decision 46, Q1)
# --------------------------------------------------------------------------


def resolve_payee_id(session: Session, payee_id: uuid.UUID | None) -> uuid.UUID | None:
    """Follow ``merged_into_id`` to the surviving payee.

    Depth-bounded rather than trusting the data: the DB CHECK only rejects
    direct self-reference, so a longer cycle would otherwise spin forever.
    """
    if payee_id is None:
        return None
    seen: set[uuid.UUID] = set()
    current = payee_id
    for _ in range(_MAX_ALIAS_DEPTH):
        if current in seen:
            log.warning("rules.payee_alias_cycle", payee_id=str(payee_id))
            return current
        seen.add(current)
        row = session.get(Payee, current)
        if row is None or row.merged_into_id is None:
            return current
        current = row.merged_into_id
    log.warning("rules.payee_alias_too_deep", payee_id=str(payee_id))
    return current


def alias_group(session: Session, payee_id: uuid.UUID) -> list[uuid.UUID]:
    """Every payee id that resolves to the same surviving payee.

    ``alias_payee`` always points at the RESOLVED target and moves the
    source's own aliases with it, so chains stay one hop deep and "the target
    plus everything pointing directly at it" is complete. This is what makes
    a retroactive rename reach payee memory: it reads posted rows across the
    whole group, not just the friendly payee's own rows.
    """
    target = resolve_payee_id(session, payee_id)
    if target is None:
        return []
    children = list(
        session.execute(select(Payee.id).where(Payee.merged_into_id == target)).scalars()
    )
    return [target, *children]


def alias_payee(
    session: Session,
    *,
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    token: ApiToken | None,
) -> None:
    """Point ``source`` at ``target``. Touches NO transaction row.

    This is the whole reason retroactive rename works: migration 0005's
    allow-list makes ``transactions.payee_id`` immutable on posted rows, so
    re-pointing history is structurally impossible on exactly the rows a
    rename wants to consolidate. Aliasing the entity engages no guard, mints
    no reversal pair, and is reversible by clearing the column.

    The source's own aliases move to the target with it, so every alias
    points straight at its surviving payee, which is all ``alias_group``
    reads (#1609). The audit row names them.
    """
    if source_id == target_id:
        raise ValueError("a payee cannot be aliased to itself")
    source = session.get(Payee, source_id)
    target = session.get(Payee, target_id)
    if source is None or target is None:
        raise ValueError("payee not found")
    # Aliasing onto something that is itself aliased would build a chain the
    # depth bound then has to walk; collapse to the surviving payee instead.
    resolved_target = resolve_payee_id(session, target_id)
    if resolved_target == source_id:
        raise ValueError("that alias would create a cycle")
    before = source.merged_into_id
    aliases = list(
        session.execute(
            select(Payee).where(Payee.merged_into_id == source_id).order_by(Payee.id)
        ).scalars()
    )
    for payee in (source, *aliases):
        payee.merged_into_id = resolved_target
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="payee.merge",
        entity_type="payee",
        entity_id=source_id,
        before={"merged_into_id": str(before) if before else None},
        after={
            "merged_into_id": str(resolved_target),
            "moved_aliases": [str(payee.id) for payee in aliases],
        },
    )


def blind_index_for(pattern: str) -> str:
    """The blind index of a rule's match text, with the normalization the
    predicate applies: two texts that match identically get one index (a
    trade rule card's fingerprint, ``suggestions``)."""
    return crypto.blind_index(core_ledger.normalize_payee(pattern))


# --------------------------------------------------------------------------
# CRUD + lifecycle
# --------------------------------------------------------------------------


class RuleError(Exception):
    """A rule request the service refuses (bad shape, bad transition)."""


_EDITABLE = {
    "type",
    "priority",
    "account_ids",
    "match_field",
    "match_mode",
    "match_text",
    "amount_exact",
    "amount_min",
    "amount_max",
    "direction",
    "effective_from",
    "category_id",
    "payee_name",
    "tags",
    "pair_account_a",
    "pair_account_b",
    "window_days",
    "payee_scope_id",
    "note",
}

_TEXT_MATCH_FIELDS = ("match_field", "match_mode", "match_text")

# What a transfer_link rule links: its pair and everything that narrows or
# widens it. An edit of these on an active rule reaches into history exactly
# like an activation, so it is projected and, when it links anything now,
# confirmed like one (decision 241; it was frozen, decision 66).
_PAIR_SCOPE = (
    "type",
    "pair_account_a",
    "pair_account_b",
    "amount_exact",
    "effective_from",
    "window_days",
    "payee_scope_id",
    *_TEXT_MATCH_FIELDS,
)


# One action per type, and what picks a rule's rows. A rename takes a name,
# tags (#1728) or both; the others need every field here. The DB CHECKs
# (rules_action_shape, rules_match_shape, rules_amount_shape and the column
# CHECKs on type, match_field, match_mode and direction) say the same and stay
# the backstop; a wrong combination is refused here first, in words (#728),
# because the database's refusal quotes the INSERT and its parameters.
_ACTION: dict[str, tuple[str, ...]] = {
    TYPE_CATEGORIZE: ("category_id",),
    TYPE_RENAME: ("payee_name", "tags"),
    TYPE_TRANSFER_LINK: ("pair_account_a", "pair_account_b"),
}
_TEXT_MATCH = ("match_field", "match_mode", "match_text")
# A transfer_link rule carries none of these: its account pair is its scope.
# Its one text match is a payee prefix (decision 236), checked in
# ``validate_shape``.
_ROW_SCOPE = ("account_ids", "direction", "amount_min", "amount_max")
_CHOICES: dict[str, tuple[str, ...]] = {
    "match_field": tuple(core_rules.MatchField),
    "match_mode": tuple(core_rules.MatchMode),
    "direction": tuple(core_rules.Direction),
}


def _one_of(values: Iterable[str]) -> str:
    listed = list(values)
    return listed[0] if len(listed) == 1 else f"{', '.join(listed[:-1])} or {listed[-1]}"


def _label(fields: Iterable[str], names: Mapping[str, str]) -> str:
    """The caller's words for these fields: MCP says ``category`` and
    ``pair_accounts`` where the service and REST say ``category_id`` and
    ``pair_account_a`` / ``pair_account_b``."""
    return " and ".join(dict.fromkeys(names.get(field, field) for field in fields))


def _action_words(rule_type: str, names: Mapping[str, str]) -> str:
    if rule_type == TYPE_RENAME:
        return " or ".join(names.get(field, field) for field in _ACTION[rule_type]) + " (or both)"
    words = _label(_ACTION[rule_type], names)
    if rule_type == TYPE_CATEGORIZE:
        return f"{words} (or securities_trade)"
    if rule_type == TYPE_TRANSFER_LINK:
        return f"{words} (two different accounts)"
    return words


def takes(rule_type: str, names: Mapping[str, str] | None = None) -> str:
    """One sentence on the arguments a rule of ``rule_type`` takes, in the
    caller's words (``names``): what a refusal ends with."""
    action = _action_words(rule_type, names or {})
    if rule_type == TYPE_TRANSFER_LINK:
        return (
            f"a transfer_link rule takes {action}, and only amount_exact, effective_from, "
            "window_days and a payee prefix (match_field='payee', match_mode='prefix', "
            "match_text) narrow or widen it"
        )
    return (
        f"a {rule_type} rule takes {action} and picks its rows with match_field, match_mode "
        "and match_text (match_field='payee' matches on the payee)"
    )


def check_fields_for_type(
    rule_type: object, present: Collection[str], *, names: Mapping[str, str] | None = None
) -> None:
    """Refuse a rule whose fields do not fit its type, before any SQL (#728).

    ``present`` is the set of fields the rule would carry (non-null). Each
    type takes exactly one action, a transfer_link rule takes no row
    predicate, the three text-match fields go together, and an exact amount
    excludes a range. ``names`` maps a field to the caller's word for it, so
    an MCP answer names the tool's arguments and a REST one the body's."""
    names = names or {}
    if not isinstance(rule_type, str) or rule_type not in TYPES:
        raise RuleError(f"type must be {_one_of(TYPES)}")
    foreign = [
        field
        for owner in TYPES
        if owner != rule_type
        for field in _ACTION[owner]
        if field in present
    ]
    if foreign:
        owner = next(t for t in TYPES if foreign[0] in _ACTION[t])
        raise RuleError(
            f"{_label(foreign[:1], names)} is for type='{owner}': {takes(rule_type, names)}"
        )
    if rule_type == TYPE_TRANSFER_LINK:
        scoped = [field for field in _ROW_SCOPE if field in present]
        if scoped:
            raise RuleError(
                f"{_label(scoped[:1], names)} is for categorize and rename rules: "
                f"{takes(rule_type, names)}"
            )
    enough = any if rule_type == TYPE_RENAME else all
    if not enough(field in present for field in _ACTION[rule_type]):
        raise RuleError(f"a {rule_type} rule needs {_action_words(rule_type, names)}")
    matched = [field for field in _TEXT_MATCH if field in present]
    if matched and len(matched) != len(_TEXT_MATCH):
        raise RuleError(
            "match_field, match_mode and match_text go together: send all three or none "
            f"(got only {_label(matched, names)})"
        )
    if "amount_exact" in present and ("amount_min" in present or "amount_max" in present):
        raise RuleError("amount_exact cannot be combined with amount_min or amount_max")


def validate_shape(values: Mapping[str, object]) -> None:
    """``check_fields_for_type`` over a rule's field values (a None value is
    an unset field), plus the values the database would otherwise refuse:
    the closed vocabularies and a pair of two different accounts."""
    present = {
        field
        for field, value in values.items()
        if value is not None and not (field == "tags" and not value)
    }
    check_fields_for_type(values.get("type"), present)
    for field, choices in _CHOICES.items():
        if field in present and values[field] not in choices:
            raise RuleError(f"{field} must be {_one_of(choices)}")
    if values.get("type") == TYPE_TRANSFER_LINK:
        if values["pair_account_a"] == values["pair_account_b"]:
            raise RuleError("a transfer_link pair needs two different accounts")
        if "match_field" in present and (
            values["match_field"] != core_rules.MatchField.PAYEE
            or values.get("match_mode") != core_rules.MatchMode.PREFIX
        ):
            raise RuleError(
                "a transfer_link rule matches text only as a payee prefix: "
                "match_field='payee' and match_mode='prefix'"
            )
        if "match_field" in present and "payee_scope_id" in present:
            raise RuleError(
                "a transfer_link rule is scoped by a payee prefix or by a payee, not both"
            )


def validate_payee_scope(
    session: Session, payee_scope_id: object, *, rule_type: str | None
) -> None:
    """A payee scope narrows a declared pair, so only a transfer_link rule
    carries one, and it must name a payee that exists (decision 67). The DB
    CHECK ``rules_payee_scope_shape`` and the FK are the backstop."""
    if payee_scope_id is None:
        return
    if not isinstance(payee_scope_id, uuid.UUID):
        raise RuleError("payee_scope_id must be a payee id")
    if rule_type is not None and rule_type != TYPE_TRANSFER_LINK:
        raise RuleError("a payee scope applies only to transfer_link rules")
    if session.get(Payee, payee_scope_id) is None:
        raise RuleError("payee_scope_id names no payee")


def _shape(rule: Rule) -> dict[str, Any]:
    """The audit row's view of a rule. A transfer_link rule's window and payee
    scope ride along: widening either widens a drift-blind operation, so who
    set it and when must be answerable from the audit log."""
    shape: dict[str, Any] = {"type": rule.type, "state": rule.state, "priority": rule.priority}
    if rule.type == TYPE_TRANSFER_LINK:
        shape["window_days"] = effective_window_days(rule.window_days)
        if rule.payee_scope_id is not None:
            shape["payee_scope_id"] = str(rule.payee_scope_id)
        if rule.match_text:
            shape["payee_prefix"] = rule.match_text
        if rule.amount_exact is not None:
            shape["amount_exact"] = str(rule.amount_exact)
        if rule.effective_from is not None:
            shape["effective_from"] = rule.effective_from.isoformat()
    if rule.tags:
        shape["tags"] = [tag.name for tag in tags_service.ordered(rule.tags)]
    return shape


def _audit(
    session: Session,
    *,
    action: str,
    rule: Rule,
    token: ApiToken | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="rule",
        entity_id=rule.id,
        before=before,
        after=after or _shape(rule),
    )


def _check_category_target(session: Session, category_id: object, account_ids: object) -> None:
    """A categorize rule never books to a system account (decision 103): its
    target is a category, or a real account (the transfer sugar) — except
    ``equity.securities``, "Securities trade" (decision 119), for a rule
    scoped to brokerage accounts whose holdings come from the feed: every one
    of a non-empty ``account_ids``. Purser never detects a trade itself."""
    if not isinstance(category_id, uuid.UUID):
        return
    from purser import ledger as ledger_service
    from purser.models import Account

    target = session.get(Account, category_id)
    if target is None or not ledger_service.is_system_account(target):
        return
    if target.path != ledger_service.SECURITIES_PATH:
        raise RuleError(
            f"{target.path} is a system account: {target.path} entries are Purser's own, "
            "never a rule's"
        )
    ids = list(account_ids) if isinstance(account_ids, list | tuple | set | frozenset) else []
    if not ids:
        raise RuleError(
            f"{target.path} is a system account: a rule that marks rows as a securities trade "
            "must name its brokerage accounts (account_ids), since Purser never decides on its "
            "own which rows are trades"
        )
    for account_id in ids:
        account = session.get(Account, account_id)
        if account is None:
            raise RuleError(f"account_ids names no account {account_id}")
        refusal = ledger_service.securities_trade_refusal(account)
        if refusal is not None:
            raise RuleError(f"a securities-trade rule: {refusal}")


def create(
    session: Session,
    *,
    fields: dict[str, object],
    token: ApiToken | None,
    activate: bool = False,
    from_link: dict[str, object] | None = None,
) -> Rule:
    """Create a rule: a draft unless ``activate``. The caller checks the
    ``write`` scope (the API dependency), not here. ``from_link`` is the
    link a person just made with "Link these automatically from now on"
    (decision 241): that rule is created active, its start the link's date
    unless the person also confirmed the earlier pairs' count; recorded on
    the audit row."""
    unknown = set(fields) - _EDITABLE
    if unknown:
        raise RuleError(f"unknown rule fields: {sorted(unknown)}")
    if activate and fields.get("type") == TYPE_TRANSFER_LINK and from_link is None:
        # A pair rule links history the moment it is active, and a merge is
        # drift-blind, so its activation always confirms the projected link
        # count (set_state, decision 46 Q2). Creating it active would skip
        # that confirmation (#436 made activate-on-create reachable).
        raise RuleError(
            "a transfer_link rule is created as a draft: activate it with its projected "
            "link count confirmed (POST /rules/{id}/state with confirm_links)"
        )
    validate_shape(fields)
    _check_category_target(session, fields.get("category_id"), fields.get("account_ids"))
    validate_window_days(fields.get("window_days"), rule_type=str(fields.get("type")))
    validate_payee_scope(session, fields.get("payee_scope_id"), rule_type=str(fields.get("type")))
    rule = Rule(**fields)
    rule.state = STATE_ACTIVE if activate else STATE_DRAFT
    rule.created_by = token.id if token else None
    session.add(rule)
    session.flush()
    after = _shape(rule)
    if from_link is not None:
        after["from_link"] = from_link
    _audit(session, action="rule.create", rule=rule, token=token, after=after)
    return rule


def update(
    session: Session,
    *,
    rule_id: uuid.UUID,
    changes: dict[str, object],
    token: ApiToken | None,
    confirmed_links: int | None = None,
) -> Rule:
    """Edit a rule. An active transfer_link rule is edited directly
    (decision 241, replacing decision 66's freeze): a change to what it
    links is projected before and after, and when the edit adds links (pairs
    the edited rule would link now that the rule as it was would not) the
    save needs that count confirmed (``confirmed_links``), the way
    activation does; those links are then made at once (:func:`link_now`).
    An edit that adds none, a narrowing one included, saves directly; what
    the rule would link anyway stays with the ordinary pass."""
    unknown = set(changes) - _EDITABLE
    if unknown:
        raise RuleError(f"unknown rule fields: {sorted(unknown)}")
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("rule not found")
    if rule.state == STATE_ARCHIVED:
        raise RuleError("archived rules are immutable; create a new one")
    new_type = str(changes.get("type", rule.type))
    # The rule as it would read after the edit: an edit is held to the same
    # shape as a create (#728).
    validate_shape({field: changes.get(field, getattr(rule, field)) for field in _EDITABLE})
    validate_window_days(changes.get("window_days", rule.window_days), rule_type=new_type)
    validate_payee_scope(
        session, changes.get("payee_scope_id", rule.payee_scope_id), rule_type=new_type
    )
    if "category_id" in changes or "account_ids" in changes:
        _check_category_target(
            session,
            changes.get("category_id", rule.category_id),
            changes.get("account_ids", rule.account_ids),
        )
    moved = (
        rule.state == STATE_ACTIVE
        and new_type == TYPE_TRANSFER_LINK
        and any(key in changes and changes[key] != getattr(rule, key) for key in _PAIR_SCOPE)
    )
    # What the rule links now, before the edit: the confirm counts only what
    # the edit adds (decision 241).
    current_decl = _declared_of(session, rule) if moved else None
    current = _link_keys(session, current_decl) if current_decl is not None else set()
    before = _shape(rule)
    for key, value in changes.items():
        setattr(rule, key, value if key != "tags" else value or [])
    rule.updated_at = datetime.now(UTC)
    session.flush()
    edited = _declared_of(session, rule) if moved else None
    added = (_link_keys(session, edited) - current) if edited is not None else set()
    projected = len(added)
    if projected and confirmed_links != projected:
        # The caller's transaction is rolled back with this refusal.
        raise RuleError(
            f"this change would link {projected} more pair(s) now; re-send with "
            f"confirm_links={projected} to proceed"
        )
    after = _shape(rule)
    if projected:
        after["confirmed_links"] = projected
    _audit(session, action="rule.update", rule=rule, token=token, before=before, after=after)
    if projected:
        link_now(session, rule, only=added)
    return rule


def _require_action(rule: Rule) -> None:
    """A deleted rule loses its category when that category is deleted
    (:func:`clear_deleted_category`) and its tags when they are, and an
    archived rule is never edited."""
    if rule.type == TYPE_CATEGORIZE and rule.category_id is None:
        raise RuleError(
            "this rule's category was deleted: create a new rule with the category it should use"
        )
    if rule.type == TYPE_RENAME and not rule.payee_name and not rule.tags:
        raise RuleError("this rule's tag was deleted: create a new rule with the tag it should add")


def set_state(
    session: Session,
    *,
    rule_id: uuid.UUID,
    state: str,
    token: ApiToken | None,
    confirmed_links: int | None = None,
) -> Rule:
    """Move a rule through draft -> active -> disabled/archived.

    Activating a ``transfer_link`` rule requires an explicit confirmation of
    the projected link count (decision 46, Q2). It is retroactive for free —
    ``auto_link_pass`` sweeps all live one-sided posted history nightly, so an
    activated rule simply starts being true — and a merge is balance-neutral,
    so §7.3's drift check cannot detect a bad one. Unbounded activation is
    that drift-blind operation applied to all history at once. The count is
    taken with the rule's own ``window_days`` (decision 66): a wider window
    puts more history in scope, which is exactly what the confirm is for.
    The confirmed links are made at once (decision 241).
    """
    if state not in {STATE_DRAFT, STATE_ACTIVE, STATE_DISABLED, STATE_ARCHIVED}:
        raise RuleError(f"unknown state {state!r}")
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("rule not found")
    if state != STATE_ARCHIVED:
        _require_action(rule)
    before: dict[str, Any] = {"state": rule.state}
    if state == STATE_ACTIVE and rule.type == TYPE_TRANSFER_LINK:
        projected = project_links(session, rule)
        if confirmed_links is None or confirmed_links != projected:
            window = effective_window_days(rule.window_days)
            raise RuleError(
                f"activating this transfer_link rule would link {projected} historical "
                f"pair(s) with legs up to {window} days apart; re-send with "
                f"confirm_links={projected} to proceed"
            )
    rule.state = state
    rule.updated_at = datetime.now(UTC)
    session.flush()
    action = {
        STATE_ACTIVE: "rule.activate",
        STATE_DISABLED: "rule.disable",
        STATE_ARCHIVED: "rule.archive",
        STATE_DRAFT: "rule.update",
    }[state]
    _audit(session, action=action, rule=rule, token=token, before=before)
    if state == STATE_ACTIVE and rule.type == TYPE_TRANSFER_LINK and confirmed_links:
        # The confirmed links are made now, not at the next pass (decision 241).
        link_now(session, rule)
    return rule


# --------------------------------------------------------------------------
# Preview / projection / apply-history
# --------------------------------------------------------------------------

# A predicate on payee or description text is answered from the search text
# cache (#141 phase 1c): the cache gives every live row that could match, and
# those rows alone are loaded and checked by the same per-row logic, so
# preview covers all history and apply-history (and the trade-rule projection
# that runs it) stops decrypting every row. Without the cache (a process that
# never builds one, or before it is built), and for a predicate with no text,
# preview decrypt-and-filters a bounded sample of history and says so, and
# apply-history walks ALL of it in keyset batches (#356), because a
# retroactive rule that silently stops at the newest N rows is wrong, not
# slow.
_SCAN_CAP = 5000
_HISTORY_BATCH = 1000
_SAMPLE_CAP = 20


def _live_conditions() -> tuple[Any, ...]:
    """Live chain heads — the same pair of conditions
    categorize._uncategorized_rows uses, minus the uncategorized filter."""
    reversed_ids = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
    return (
        Transaction.status.in_(["pending", "posted"]),
        Transaction.superseded_by.is_(None),
        Transaction.id.not_in(reversed_ids),
        # A void's zero head is no row a rule applies to (decision 174).
        ~voids.voided_clause(),
    )


def _live_heads() -> Select[Transaction]:
    """Live chain heads, newest first, with what a predicate reads loaded."""
    return (
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(*_live_conditions())
        .order_by(Transaction.date.desc(), Transaction.id.desc())
    )


def _live_count(session: Session) -> int:
    return int(
        session.execute(select(func.count(Transaction.id)).where(*_live_conditions())).scalar_one()
    )


def _text_candidates(session: Session, predicate: core_rules.Predicate) -> list[uuid.UUID] | None:
    """Every live row a text predicate could match, from the search text
    cache: a superset (each word of the rule's normalized text appears in the
    folded field), checked row by row by the caller. ``None`` when the
    predicate reads no text or the cache is not ready."""
    if predicate.match_field is None or predicate.match_text is None:
        return None
    from purser.search import textcache

    store = textcache.ready()
    if store is None:
        return None
    words = core_ledger.normalize_payee(predicate.match_text).split()
    if not words:
        return []  # an empty needle matches nothing (core_rules.text_matches)
    fields = {
        core_rules.MatchField.PAYEE: ("payee",),
        core_rules.MatchField.DESCRIPTION: ("desc",),
        core_rules.MatchField.PAYEE_OR_DESCRIPTION: ("payee", "desc"),
    }[predicate.match_field]
    return store.rule_candidates(session, fields, words)


def _on_accounts(accounts: Collection[uuid.UUID] | None) -> tuple[Any, ...]:
    """SQL: the row has a posting on one of ``accounts`` (no condition for
    None): the only rows a rule scoped to those accounts can select."""
    if accounts is None:
        return ()
    on = select(Posting.id).where(
        Posting.transaction_id == Transaction.id, Posting.account_id.in_(accounts)
    )
    return (on.exists(),)


def _batches_among(
    session: Session, ids: list[uuid.UUID], *, within: Collection[uuid.UUID] | None = None
) -> Iterator[list[Transaction]]:
    """The live rows among ``ids`` (on an account of ``within``, when
    given), newest first (the full walk's order), in batches of
    ``_HISTORY_BATCH`` with what a predicate reads loaded."""
    if not ids:
        return
    from sqlalchemy import bindparam
    from sqlalchemy.dialects.postgresql import ARRAY
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID

    wanted = bindparam("candidate_ids", ids, type_=ARRAY(PG_UUID(as_uuid=True)))
    ordered = list(
        session.execute(
            select(Transaction.id)
            .where(*_live_conditions(), Transaction.id == func.any(wanted), *_on_accounts(within))
            .order_by(Transaction.date.desc(), Transaction.id.desc())
        ).scalars()
    )
    for start in range(0, len(ordered), _HISTORY_BATCH):
        chunk = ordered[start : start + _HISTORY_BATCH]
        loaded = session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id.in_(chunk))
        ).scalars()
        by_id = {t.id: t for t in loaded}
        yield [by_id[i] for i in chunk]


def _live_rows(session: Session) -> list[Transaction]:
    """The newest ``_SCAN_CAP`` live rows: preview's sample window."""
    return list(session.execute(_live_heads().limit(_SCAN_CAP)).scalars())


def _live_row_batches(
    session: Session, *, within: Collection[uuid.UUID] | None = None
) -> Iterator[list[Transaction]]:
    """Every live row (on an account of ``within``, when given), newest
    first, in keyset batches of ``_HISTORY_BATCH``.

    The cursor is the last row's ``(date, id)`` — the sort key itself — so no
    row is read twice or skipped however large the ledger is, and each batch
    is one query plus its eager loads rather than the whole history in memory.
    """
    cursor: tuple[date_type, uuid.UUID] | None = None
    while True:
        stmt = _live_heads().where(*_on_accounts(within)).limit(_HISTORY_BATCH)
        if cursor is not None:
            stmt = stmt.where(tuple_(Transaction.date, Transaction.id) < cursor)
        batch = list(session.execute(stmt).scalars())
        if batch:
            yield batch
        if len(batch) < _HISTORY_BATCH:
            return
        cursor = (batch[-1].date, batch[-1].id)


def _candidate_of(tx: Transaction) -> core_rules.Candidate | None:
    """The row as a rule predicate reads it, or None when no rule may touch
    it: a row with no real leg, or a securities trade's cash (a leg on a
    system account, decision 103), which moves only with its trade."""
    real = next((p for p in tx.postings if not p.account.is_virtual), None)
    if real is None:
        return None
    if any(
        p.account.is_virtual and p.account.type in core_ledger.SYSTEM_ACCOUNT_TYPES
        for p in tx.postings
    ):
        return None
    return core_rules.Candidate(
        account_id=str(real.account_id),
        amount=Decimal(real.amount),
        date=tx.date,
        payee=tx.payee.name if tx.payee else None,
        description=tx.description,
    )


def preview(
    session: Session, *, predicate: core_rules.Predicate, limit: int = _SAMPLE_CAP
) -> dict[str, object]:
    """Dry-run a predicate over history: how many live rows it would touch,
    with a small sample. A text predicate with the search text cache ready
    covers every live row; otherwise the count is exact over the newest
    ``_SCAN_CAP`` and ``scanned``/``scan_capped`` say so rather than implying
    totality."""
    candidates = _text_candidates(session, predicate)
    batches: Iterable[list[Transaction]]
    if candidates is not None:
        # All history, a batch at a time: only the count and the newest
        # matches are kept, however many rows the candidates are.
        batches = _batches_among(session, candidates)
        scanned, capped = _live_count(session), False
    else:
        window = _live_rows(session)
        batches = [window]
        scanned, capped = len(window), len(window) >= _SCAN_CAP
    matched = 0
    sample: list[dict[str, object]] = []
    for batch in batches:
        for tx in batch:
            candidate = _candidate_of(tx)
            if candidate is None or not core_rules.matches(predicate, candidate):
                continue
            matched += 1
            if len(sample) < limit:
                sample.append(
                    {
                        "id": str(tx.id),
                        "date": tx.date.isoformat(),
                        "payee": tx.payee.name if tx.payee else None,
                        "description": tx.description,
                    }
                )
    return {
        "matched": matched,
        "scanned": scanned,
        "scan_capped": capped,
        "sample": sample,
    }


def _with_others(session: Session, candidate: DeclaredPair) -> list[DeclaredPair]:
    """The active declarations with ``candidate`` FIRST (replacing a rule of
    its id), so every link it covers is credited to it."""
    others = [p for p in declared_pairs(load_active(session)) if p.rule_id != candidate.rule_id]
    return [candidate, *others]


def _projection(
    session: Session, candidate: DeclaredPair, *, only: Collection[uuid.UUID] | None = None
) -> "list[PlannedAbsorb | PlannedMerge]":
    """The links the next auto-link pass would make because of ``candidate``.

    Runs the pass's own selection (``transfers.plan_auto_links``) — never a
    parallel re-implementation that could drift from it — over the active
    declarations plus ``candidate``, listed FIRST so every link it covers is
    credited to it. Absorbs count as well as merges: a declared pair also
    claims bank rows into an existing transfer's open side. ``only`` narrows
    the pool (``project_draft``).
    """
    from purser import transfers as transfers_service

    plan = transfers_service.plan_auto_links(session, _with_others(session, candidate), only=only)
    ops: list[PlannedAbsorb | PlannedMerge] = [*plan.absorbs, *plan.merges]
    return [op for op in ops if op.rule_id == candidate.rule_id]


def _split_projection(
    session: Session, candidate: DeclaredPair, *, exclude: Collection[uuid.UUID] = ()
) -> int:
    """How many split entries ``candidate`` would settle now (decision 241):
    the automatic step's own selection, over the entries on its accounts."""
    return len(_split_keys(session, candidate, exclude=exclude))


def _split_keys(
    session: Session, candidate: DeclaredPair, *, exclude: Collection[uuid.UUID] = ()
) -> set[tuple[str, uuid.UUID, uuid.UUID]]:
    from purser import split_backing

    return {
        split_backing.settlement_key(pair)
        for pair in split_backing.project_rule(
            session,
            _with_others(session, candidate),
            rule_id=candidate.rule_id,
            accounts=candidate.accounts,
            exclude=exclude,
        )
    }


def _link_keys(session: Session, candidate: DeclaredPair) -> set[tuple[str, uuid.UUID, uuid.UUID]]:
    """Every link ``candidate`` would make now, by identity: what an edit's
    confirm compares before and after (decision 241)."""
    from purser import transfers as transfers_service

    return {transfers_service.link_key(op) for op in _projection(session, candidate)} | (
        _split_keys(session, candidate)
    )


def _declared_of(session: Session, rule: Rule) -> DeclaredPair | None:
    if rule.type != TYPE_TRANSFER_LINK:
        return None
    if rule.pair_account_a is None or rule.pair_account_b is None:
        return None
    return DeclaredPair(
        rule_id=rule.id,
        accounts=frozenset({rule.pair_account_a, rule.pair_account_b}),
        amount_exact=rule.amount_exact,
        effective_from=rule.effective_from,
        window_days=effective_window_days(rule.window_days),
        payees=payee_scope_group(session, rule.payee_scope_id),
        prefix=rule.match_text if rule.match_field else None,
    )


def project_links(session: Session, rule: Rule) -> int:
    """How many links activating (or saving) this transfer_link rule would
    make now — merges of two one-sided rows, absorbs into an existing
    transfer, and split entries it settles (decision 241) — within the
    rule's own window (decision 66) and payee scope (decisions 67, 236).

    It is the confirm's number, computed from the plans the passes then
    execute, so the number the user confirms is the number they get.
    """
    candidate = _declared_of(session, rule)
    if candidate is None:
        return 0
    return len(_projection(session, candidate)) + _split_projection(session, candidate)


def link_now(
    session: Session,
    rule: Rule,
    *,
    only: Collection[tuple[str, uuid.UUID, uuid.UUID]] | None = None,
) -> int:
    """Make the links a person just confirmed the count of (decision 241):
    the active ``rule``'s planned merges, absorbs and split settlements (with
    ``only``, those of them an edit added), whatever the household option
    says. Returns how many were made; a row another writer changed or holds
    meanwhile is left for the next pass."""
    from purser import split_backing
    from purser import transfers as transfers_service

    candidate = _declared_of(session, rule)
    if candidate is None or rule.state != STATE_ACTIVE:
        return 0
    plan = transfers_service.plan_auto_links(session, _with_others(session, candidate))
    stats = transfers_service.execute_link_plan(session, plan, rule_id=rule.id, only=only)
    settled = split_backing.settle_for_rule(session, rule.id, candidate.accounts, only=only)
    return stats["transfers_absorbed"] + stats["transfers_auto_linked"] + settled


def _link_sample(op: "PlannedAbsorb | PlannedMerge") -> dict[str, object]:
    from purser import matching as matching_service
    from purser import transfers as transfers_service

    if isinstance(op, transfers_service.PlannedAbsorb):
        return {
            "kind": "absorb",
            "row_id": str(op.row.id),
            "transfer_id": str(op.leg.transfer.id),
            "dates": [op.row.date.isoformat(), op.leg.transfer.date.isoformat()],
            "amount": str(abs(op.leg.amount)),
            "gap_days": op.gap_days,
        }
    out_leg = matching_service._real_leg(op.outgoing)
    assert out_leg is not None  # a planned merge's rows are one-sided
    return {
        "kind": "merge",
        "outgoing_id": str(op.outgoing.id),
        "incoming_id": str(op.incoming.id),
        "dates": [op.outgoing.date.isoformat(), op.incoming.date.isoformat()],
        "amount": str(abs(Decimal(out_leg.amount))),
        "gap_days": op.gap_days,
    }


def preview_links(
    session: Session,
    *,
    pair_account_a: uuid.UUID,
    pair_account_b: uuid.UUID,
    amount_exact: Decimal | None = None,
    effective_from: date_type | None = None,
    window_days: int | None = None,
    match_field: str | None = None,
    match_mode: str | None = None,
    match_text: str | None = None,
    payee_scope_id: uuid.UUID | None = None,
    rule_id: uuid.UUID | None = None,
    limit: int = _SAMPLE_CAP,
) -> dict[str, object]:
    """A transfer_link rule previewed before it exists, or (``rule_id``) an
    existing one as it would read after an edit: the projection the confirm
    runs, so ``links`` is the number that confirm will ask for over the same
    history, with a small sample of what would link (``split_entries`` of it
    are split entries it would settle, decision 241). A payee prefix
    (decision 236) or a payee scope (decision 67) narrows it, refused in the
    same words as on create (:func:`validate_shape`)."""
    validate_window_days(window_days, rule_type=None)
    if match_field is not None or match_mode is not None or match_text is not None:
        validate_shape(
            {
                "type": TYPE_TRANSFER_LINK,
                "pair_account_a": pair_account_a,
                "pair_account_b": pair_account_b,
                "match_field": match_field,
                "match_mode": match_mode,
                "match_text": match_text,
                "payee_scope_id": payee_scope_id,
            }
        )
    if pair_account_a == pair_account_b:
        raise RuleError("a transfer_link pair needs two different accounts")
    if rule_id is not None:
        existing = session.get(Rule, rule_id)
        if existing is None or existing.type != TYPE_TRANSFER_LINK:
            raise RuleError("rule_id names no transfer_link rule")
    candidate = DeclaredPair(
        rule_id=rule_id or uuid.uuid4(),  # a stand-in id when nothing exists yet
        accounts=frozenset({pair_account_a, pair_account_b}),
        amount_exact=amount_exact,
        effective_from=effective_from,
        window_days=effective_window_days(window_days),
        payees=payee_scope_group(session, payee_scope_id),
        prefix=match_text,
    )
    links = _projection(session, candidate)
    split_entries = _split_projection(session, candidate)
    return {
        "type": TYPE_TRANSFER_LINK,
        "window_days": candidate.window_days,
        "links": len(links) + split_entries,
        "split_entries": split_entries,
        "sample": [_link_sample(op) for op in links[:limit]],
    }


def prefix_payees(
    session: Session, accounts: frozenset[uuid.UUID], prefix: str, *, live: bool = True
) -> frozenset[uuid.UUID]:
    """The payees of rows on ``accounts`` (live rows only, unless ``live`` is
    false: a merged transfer's voided bank rows too) whose name starts with
    ``prefix`` (``core.rules.payee_prefix_matches``, the pass's own test).
    The search text cache names the rows whose payee holds the prefix's
    words; only those rows' payees are decrypted. Without the cache, every
    payee used on the two accounts is (decision 236)."""
    from purser.search import textcache

    used = (
        select(Transaction.payee_id)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(Transaction.payee_id.is_not(None), Posting.account_id.in_(accounts))
    )
    if live:
        used = used.where(
            Transaction.status.in_(["pending", "posted"]), Transaction.superseded_by.is_(None)
        )
    store = textcache.ready()
    if store is not None:
        words = core_ledger.normalize_payee(prefix).split()
        rows = store.rule_candidates(session, ("payee",), words)
        if not rows:
            return frozenset()
        used = used.where(Transaction.id.in_(rows))
    ids = set(session.execute(used.distinct()).scalars())
    return frozenset(
        payee.id
        for payee in session.execute(select(Payee).where(Payee.id.in_(ids))).scalars()
        if core_rules.payee_prefix_matches(prefix, payee.name)
    )


def project_draft(
    session: Session,
    candidate: DeclaredPair,
    *,
    seeds: frozenset[uuid.UUID] | None,
    exclude: Collection[uuid.UUID] = (),
) -> int:
    """How many links ``candidate`` — a rule not saved yet, drafted from a
    link (decision 241) — would make now: :func:`project_links`'s number,
    planned over a narrowed pool instead of every bank row of the household,
    with the rows and transfers in ``exclude`` left out (the link being made,
    for a preview before it is made).

    The pass links a row only with a row of exactly the opposite amount, and
    only when each is the other's only fit (decisions 196, 205), so whether
    a row links depends on the rows of its absolute amount alone. The rule
    can be credited only with a pair or an absorb on its two accounts where
    a row or the waiting transfer carries a payee of ``seeds`` (the scope's
    alias group, or the payees a prefix matches; None: any row, a whole-pair
    rule). So the pool is every live row and transfer of an amount (either
    sign) that such a row or transfer has on the pair's accounts, wherever
    it is, plus the posted successor of any open pending among them
    (``transfers._one_per_bank_line`` reads it): the whole of each amount
    class the count can depend on, the waiting sides of that amount
    included. Split entries it would settle are counted over the entries on
    its two accounts."""
    from purser import lineage

    accounts = candidate.accounts
    # An open hand entry is a fit in the plan too (decision 242).
    live = (
        Transaction.status.in_(["pending", "posted", "expected"]),
        Transaction.superseded_by.is_(None),
    )
    on_pair = [Posting.account_id.in_(accounts), *live]
    if seeds is not None:
        on_pair.append(Transaction.payee_id.in_(seeds or ()))
    amounts = (
        select(func.abs(Posting.amount))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(*on_pair)
    )
    rows = session.execute(
        select(Transaction.id, Transaction.status)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(func.abs(Posting.amount).in_(amounts), *live)
        .distinct()
    ).all()
    excluded = set(exclude)
    only = {row_id for row_id, _ in rows if row_id not in excluded}
    pendings = [row_id for row_id, status in rows if status == "pending"]
    if pendings:
        only |= set(lineage.open_pending_successors(session, pendings).values()) - excluded
    transfers = len(_projection(session, candidate, only=only)) if only else 0
    return transfers + _split_projection(session, candidate, exclude=excluded)


def apply_history(
    session: Session,
    *,
    rule_id: uuid.UUID,
    token: ApiToken | None,
    dry_run: bool = True,
    posted: str = "skip",
    include_user_categorized: bool = False,
) -> dict[str, Any]:
    """Retroactively apply one rule. Dry-run by default.

    New rules do NOT silently rewrite history — this is the only path, and the
    preview's counts equal the commit's results (decision 35's
    preview-exactness rule), because both walk the identical candidate list.
    That list is drawn from EVERY live row, walked in keyset batches with no
    cap (#356); ``scanned`` reports how many rows were examined.

    A categorize rule never selects a transfer (#311): a transfer cannot take
    a category, so it is left out of that list — and so out of both runs'
    counts — and reported as ``skipped_transfers``. A split row (decision 87)
    is read-only and left out the same way, reported as ``skipped_splits``.

    An ``[account]`` rule leaves out a row whose only counterpart there is the
    other side of a pair a person said is not a transfer, or whose pair is not
    the only candidate of both its sides (decisions 196, 205), or that
    "Recommend" holds for a card (``skipped_not_a_transfer``). That is checked
    on every row before any is applied, and once more as each is applied: when
    an earlier row of the same run takes the counterpart a later row passed
    the check with, the later row is skipped then, and the commit's counts
    differ from its dry run's by that row — the one place they can (#386
    review).

    ``transfer_link`` needs no apply-history: ``auto_link_pass`` already
    sweeps all live one-sided posted history nightly, so activating the rule
    IS its retroactive application. That asymmetry is the immutability rule
    restated — linking is additive, lineage-preserving and reversible, while
    recategorizing posted rows is a correction, and corrections stay explicit.
    """
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("rule not found")
    _require_action(rule)
    return _apply_history(
        session,
        rule,
        token=token,
        dry_run=dry_run,
        posted=posted,
        include_user_categorized=include_user_categorized,
    )


def _apply_history(
    session: Session,
    rule: Rule,
    *,
    token: ApiToken | None,
    dry_run: bool,
    posted: str,
    include_user_categorized: bool,
    within: Collection[uuid.UUID] | None = None,
) -> dict[str, Any]:
    """:func:`apply_history` for a loaded ``rule``. A dry run reads nothing
    but the rule's attributes, so it also takes a rule that was never saved
    (a suggestion's draft, :func:`project_matches`). ``within`` reads only
    the rows on those accounts: exact for a rule scoped to them, which
    selects no other row, though ``scanned`` then counts only those."""
    if rule.type == TYPE_TRANSFER_LINK:
        raise RuleError(
            "transfer_link rules are retroactive via the nightly sweep; "
            "activate the rule instead of applying history"
        )
    if posted not in {"skip", "correct"}:
        raise RuleError("posted must be 'skip' or 'correct'")

    loaded = LoadedRule(
        id=rule.id,
        type=rule.type,
        priority=rule.priority,
        predicate=_predicate_of(rule),
        category_id=rule.category_id,
        payee_name=rule.payee_name,
        pair=None,
        amount_exact=rule.amount_exact,
        effective_from=rule.effective_from,
    )

    from purser import categorize as categorize_service
    from purser import ledger as ledger_service
    from purser import transfers as transfers_service

    # Selection finishes before anything is written. A posted correction
    # mints a replacement on the same date, which could sort behind the
    # cursor and be walked again; selecting first keeps the commit's
    # candidates exactly the dry run's.
    candidates: list[Transaction] = []
    automation: set[uuid.UUID] = set()
    scanned = 0
    skipped_transfers = 0
    skipped_splits = 0
    skipped_currency = 0
    skipped_not_trade_account = 0
    skipped_not_a_transfer = 0
    # The "not a transfer" memory, read once for the whole run (#386 review).
    from purser import matching

    pairs = transfers_service.SuppressedPairs()
    holds = matching.scheduled_transfer_holds(session) if rule.type == TYPE_CATEGORIZE else {}
    # A text predicate's candidates come from the search text cache; every
    # other live row cannot match it, so it is counted as scanned unread.
    text_candidates = _text_candidates(session, loaded.predicate)
    if text_candidates is None:
        batches = _live_row_batches(session, within=within)
    else:
        batches = _batches_among(session, text_candidates, within=within)
        scanned = _live_count(session)
    for batch in batches:
        if text_candidates is None:
            scanned += len(batch)
        selected: list[Transaction] = []
        for tx in batch:
            candidate = _candidate_of(tx)
            if candidate is None or not core_rules.matches(loaded.predicate, candidate):
                continue
            if tx.id in holds:
                continue
            if rule.type == TYPE_CATEGORIZE and transfers_service.is_transfer(tx):
                # A transfer cannot take a category (decision 62's shapes): a
                # plain one has no category leg, and a split loan payment's one
                # category leg is its interest. Applying the rule would fail on it
                # (or, for a real-account target, re-point the transfer), and the
                # automation-categorized test can admit one — an [account]
                # conversion in place is audited as transaction.categorize.
                # Skipped before selection, so the dry run is the commit (#311).
                skipped_transfers += 1
                continue
            if rule.type == TYPE_CATEGORIZE and transfers_service.split_lines(tx):
                # A split row is read-only (decision 87): its category legs are
                # lines, not the row's category, and _flat_legs refuses it.
                skipped_splits += 1
                continue
            if (
                rule.type == TYPE_CATEGORIZE
                and rule.category_id is not None
                and not categorize_service.fits_currency(session, tx, rule.category_id)
            ):
                # v1 is single-currency per transaction: the category would
                # be refused on this row (#361). Skipped before selection, so
                # the dry run is the commit.
                skipped_currency += 1
                continue
            if (
                rule.type == TYPE_CATEGORIZE
                and rule.category_id is not None
                and not categorize_service.fits_securities_target(session, tx, rule.category_id)
            ):
                # A "Securities trade" rule (decision 119) on an account whose
                # holdings are now tracked by hand: such a row is recorded as
                # a trade instead. Skipped before selection, like a currency.
                skipped_not_trade_account += 1
                continue
            if (
                rule.type == TYPE_CATEGORIZE
                and rule.category_id is not None
                and transfers_service.machine_answer_refusal(
                    session, tx, rule.category_id, pairs=pairs
                )
                is not None
            ):
                # An '[account]' target whose counterpart for this row is the
                # other side of a pair a person said is not a transfer: the
                # automatic conversion would undo that decision (#386 review).
                skipped_not_a_transfer += 1
                continue
            selected.append(tx)
        if rule.type == TYPE_CATEGORIZE:
            # Per batch, so the IN list stays one batch long.
            automation |= hand_entries.set_by_automation(session, selected)
        candidates.extend(selected)

    result: dict[str, Any] = {
        "rule_id": str(rule.id),
        "type": rule.type,
        "dry_run": dry_run,
        "scanned": scanned,
        "matched": len(candidates),
        "pending": 0,
        "posted": 0,
        "skipped_user_categorized": 0,
        "skipped_transfers": skipped_transfers,
        "skipped_splits": skipped_splits,
        "skipped_currency": skipped_currency,
        "skipped_not_trade_account": skipped_not_trade_account,
        "skipped_not_a_transfer": skipped_not_a_transfer,
        "payees_aliased": 0,
        "tagged": 0,
    }

    if rule.type == TYPE_CATEGORIZE:
        from purser.categorize import UNCATEGORIZED_PATHS

        for tx in candidates:
            virtual = next((p for p in tx.postings if p.account.is_virtual), None)
            uncategorized = virtual is not None and virtual.account.path in UNCATEGORIZED_PATHS
            if not uncategorized and tx.id not in automation and not include_user_categorized:
                result["skipped_user_categorized"] += 1
                continue
            if tx.status == "posted" and posted == "skip":
                continue
            counted = "posted" if tx.status == "posted" else "pending"
            if not dry_run and rule.category_id is not None:
                try:
                    ledger_service.lock_rows(session, [tx], skip_locked=True)
                    if matching.scheduled_transfer_holds(session, only=[tx.id]):
                        continue
                    categorize_service._apply_category(
                        session,
                        tx,
                        rule.category_id,
                        provenance={
                            "source": "rule",
                            "rule_id": str(rule.id),
                            "stage": "apply_history",
                        },
                        actor_token_id=token.id if token else None,
                        token=token,
                        pairs=pairs,
                    )
                except transfers_service.MachineAnswerRefused:
                    # An earlier row of this run took the counterpart this
                    # row's '[account]' answer passed the selection check
                    # with; what is left is a pair a person said is not a
                    # transfer (#386 review). Nothing was written for it.
                    result["skipped_not_a_transfer"] += 1
                    continue
                except (ledger_service.RowBusy, ledger_service.RowChanged):
                    # The '[account]' conversion met a row another writer
                    # holds (a sale linking it, decision 103): it stays as it
                    # is, and the count says what was applied.
                    continue
            result[counted] += 1
    elif rule.payee_name:
        # Retroactive rename ALIASES the payee entity; no transaction is
        # touched, so the posted guard is never engaged and no reversal pair
        # pollutes the register (decision 46, Q1).
        from purser import ledger as ledger_service

        sources = {tx.payee_id for tx in candidates if tx.payee_id is not None}
        target = ledger_service.resolve_payee(session, rule.payee_name)
        sources.discard(target.id)
        result["payees_aliased"] = len(sources)
        result["pending"] = len(candidates)
        if not dry_run:
            for source_id in sources:
                alias_payee(session, source_id=source_id, target_id=target.id, token=token)
    if rule.tags:
        result["pending"] = len(candidates)
        given = tags_service.RuleMatches(rule.id, {tx.stable_id for tx in candidates})
        result["tagged"] = tags_service.from_rules(
            session, [given], token_id=token.id if token else None, dry_run=dry_run
        )

    if not dry_run:
        mark_applied(session, [rule.id])
        audit.record(
            session,
            actor_token_id=token.id if token else None,
            action="rule.apply_history",
            entity_type="rule",
            entity_id=rule.id,
            after=dict(result),
        )
    return result


def project_matches(session: Session, rule: Rule) -> int:
    """How many live rows a categorize rule's apply-history would select
    (its dry run's ``matched``): the projected count a trade_rule accept
    answers with (decision 119), before the rule is activated or applied.
    ``rule`` may be one never saved: a trade_rule card counts its draft so
    (decision 234)."""
    result = _apply_history(
        session,
        rule,
        # A rule scoped to accounts selects rows on them only: read only
        # those, so the count costs that account's rows, not the ledger's.
        within=rule.account_ids or None,
        token=None,
        dry_run=True,
        posted="correct",
        include_user_categorized=True,
    )
    return int(result["matched"])


def project_tagged(session: Session, rule: Rule) -> tuple[int, bool]:
    """How many recorded transactions a rename rule's apply-history would tag,
    and whether that is all of them: it stops after the newest ``_SCAN_CAP``
    rows the rule could match, so it costs the same on any ledger."""
    predicate = _predicate_of(rule)
    within = rule.account_ids or None
    possible = _text_candidates(session, predicate)
    batches = (
        _live_row_batches(session, within=within)
        if possible is None
        else _batches_among(session, possible, within=within)
    )
    found: set[uuid.UUID] = set()
    read, complete = 0, True
    for batch in batches:
        if read >= _SCAN_CAP:
            complete = False
            break
        read += len(batch)
        found.update(
            tx.stable_id
            for tx in batch
            if (row := _candidate_of(tx)) is not None and core_rules.matches(predicate, row)
        )
    given = [tags_service.RuleMatches(rule.id, found)]
    return tags_service.from_rules(session, given, token_id=None, dry_run=True), complete


# --------------------------------------------------------------------------
# transfer_link rules as a person reads them (decision 241)
# --------------------------------------------------------------------------


def transfer_sentence(
    session: Session,
    *,
    pair_account_a: uuid.UUID,
    pair_account_b: uuid.UUID,
    payee_scope_id: uuid.UUID | None = None,
    prefix: str | None = None,
    amount_exact: Decimal | None = None,
    window_days: int | None = None,
    effective_from: date_type | None = None,
) -> str:
    """A transfer_link rule in one sentence: its two accounts (by name, in
    either direction), who, how much, how many days apart, from when. The one
    renderer the link preview, the rule list and an agent's answer share."""
    names = {
        account.id: account.name
        for account in session.scalars(
            select(Account).where(Account.id.in_([pair_account_a, pair_account_b]))
        )
    }
    if prefix:
        who = f'when a side\'s payee starts with "{prefix}"'
    elif payee_scope_id is not None:
        root = resolve_payee_id(session, payee_scope_id)
        payee = session.get(Payee, root) if root is not None else None
        who = f'when a side\'s payee is "{payee.name if payee else "?"}" or an alias'
    else:
        who = "for any payee"
    amount = f"of exactly {abs(amount_exact)}" if amount_exact is not None else "of any amount"
    days = effective_window_days(window_days)
    start = f", from {effective_from.isoformat()}" if effective_from is not None else ""
    return (
        f"Link transfers between {names.get(pair_account_a, '?')} and "
        f"{names.get(pair_account_b, '?')} {who}, {amount}, up to {days} "
        f"day{'' if days == 1 else 's'} apart{start}"
    )


def rule_names(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, tuple[str, str]]:
    """Each rule's type and short name, what it matches → what it does ("Whole Foods →
    Groceries", "WHOLEFDS → Whole Foods"; a transfer_link rule its sentence),
    for the rows it touched (#1484): one read for the rules and one for the
    accounts they name. Any state: an archived rule is still named."""
    from purser.ledger.accounts import SECURITIES_PATH

    named = select(Rule).options(selectinload(Rule.tags)).where(Rule.id.in_(set(ids)))
    rules = list(session.scalars(named)) if ids else []
    account_ids = {
        a for rule in rules for a in (*(rule.account_ids or []), rule.category_id) if a is not None
    }
    names = (
        {
            account.id: account
            for account in session.scalars(select(Account).where(Account.id.in_(account_ids)))
        }
        if account_ids
        else {}
    )
    out: dict[uuid.UUID, tuple[str, str]] = {}
    for rule in rules:
        if rule.type == TYPE_TRANSFER_LINK:
            out[rule.id] = (rule.type, rule_sentence(session, rule) or "a transfer rule")
            continue
        if rule.match_text:
            subject = rule.match_text
        elif rule.account_ids:
            subject = " or ".join(names[a].name for a in rule.account_ids if a in names)
        elif any(
            v is not None
            for v in (
                rule.amount_exact,
                rule.amount_min,
                rule.amount_max,
                rule.direction,
                rule.effective_from,
            )
        ):
            # Matched on amount, direction or date only: no words to quote.
            subject = "a rule"
        else:
            subject = "every transaction"
        if rule.type == TYPE_RENAME:
            added = [tag.name for tag in tags_service.ordered(rule.tags)]
            target = ", ".join([rule.payee_name, *added] if rule.payee_name else added)
            target = target or "a deleted tag"
        else:
            category = names.get(rule.category_id) if rule.category_id else None
            if category is None:
                target = "a deleted category"
            elif str(category.path) == SECURITIES_PATH:
                target = "Securities trade"
            elif category.is_virtual:
                target = category.name
            else:
                target = f"[{category.name}]"
        out[rule.id] = (rule.type, f"{subject} → {target}")
    return out


def live_rules_filing_to(session: Session, category_id: uuid.UUID) -> list[str]:
    """The names of the rules not deleted (archived) that file rows to a
    category, in evaluation order: they keep it from being deleted."""
    ids = list(
        session.scalars(
            select(Rule.id)
            .where(Rule.category_id == category_id, Rule.state != STATE_ARCHIVED)
            .order_by(Rule.priority, Rule.created_at, Rule.id)
        )
    )
    names = rule_names(session, ids)
    return [names[rule_id][1] for rule_id in ids]


def clear_deleted_category(
    session: Session, category: Account, *, actor_token_id: uuid.UUID | None
) -> None:
    """Take a category about to be deleted off the deleted (archived) rules
    that file to it (#1609): each is kept only so the audit log stays
    readable, and its own audit row says which category it had."""
    archived = session.scalars(
        select(Rule)
        .where(Rule.category_id == category.id, Rule.state == STATE_ARCHIVED)
        .order_by(Rule.id)
        .with_for_update()
    ).all()
    for rule in archived:
        rule.category_id = None
        rule.updated_at = datetime.now(UTC)
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="rule.update",
            entity_type="rule",
            entity_id=rule.id,
            before={"category_id": str(category.id), "category": category.path},
            after={**_shape(rule), "category_id": None, "reason": "category_deleted"},
        )
    session.flush()


def archive_emptied(session: Session, tag: Tag, *, actor_token_id: uuid.UUID | None) -> None:
    """Delete (archive) the rules that only add ``tag``, which is about to be
    deleted: nothing would be left for them to do (#1728)."""
    for rule in session.scalars(
        select(Rule)
        .where(
            Rule.type == TYPE_RENAME, Rule.state != STATE_ARCHIVED, Rule.tags.any(Tag.id == tag.id)
        )
        .order_by(Rule.id)
        .with_for_update()
    ):
        if rule.payee_name or any(other.id != tag.id for other in rule.tags):
            continue
        before = {"state": rule.state}
        rule.state = STATE_ARCHIVED
        rule.updated_at = datetime.now(UTC)
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="rule.archive",
            entity_type="rule",
            entity_id=rule.id,
            before=before,
            after={**_shape(rule), "reason": "tag_deleted"},
        )
    session.flush()


def rule_sentence(session: Session, rule: Rule) -> str | None:
    """:func:`transfer_sentence` for a stored rule; None for other types."""
    if rule.type != TYPE_TRANSFER_LINK or rule.pair_account_a is None:
        return None
    assert rule.pair_account_b is not None
    return transfer_sentence(
        session,
        pair_account_a=rule.pair_account_a,
        pair_account_b=rule.pair_account_b,
        payee_scope_id=rule.payee_scope_id,
        prefix=rule.match_text if rule.match_field else None,
        amount_exact=rule.amount_exact,
        window_days=rule.window_days,
        effective_from=rule.effective_from,
    )


def covering_rule(
    session: Session,
    a: uuid.UUID,
    b: uuid.UUID,
    payee_root: uuid.UUID | None,
    payee_name: str | None,
) -> Rule | None:
    """A transfer_link rule on this pair that already says what a link's
    drafted rule would (decision 241, as decision 67's cards read it): the
    whole pair, a payee scope in the same alias group, or a payee prefix
    the payee starts with. Any state but archived (a draft or a paused rule
    is the person's call about the pair); an active one first. Its window,
    amount and start are not compared."""
    rows = session.scalars(
        select(Rule)
        .where(
            Rule.type == TYPE_TRANSFER_LINK,
            Rule.state != STATE_ARCHIVED,
            or_(
                (Rule.pair_account_a == a) & (Rule.pair_account_b == b),
                (Rule.pair_account_a == b) & (Rule.pair_account_b == a),
            ),
        )
        .order_by(Rule.state != STATE_ACTIVE, Rule.created_at, Rule.id)
    )

    def covers(rule: Rule) -> bool:
        if rule.match_text:
            return payee_name is not None and core_rules.payee_prefix_matches(
                rule.match_text, payee_name
            )
        if rule.payee_scope_id is None:
            return True
        return (
            payee_root is not None and resolve_payee_id(session, rule.payee_scope_id) == payee_root
        )

    return next((rule for rule in rows if covers(rule)), None)


_LINK_ACTIONS = ("transfer.auto_link", "transfer.absorb", "merge.create")


def rule_links(session: Session, rule: Rule, *, limit: int = 50) -> list[dict[str, Any]]:
    """The links this transfer_link rule made that still stand, newest
    first (decision 241): read from the audit rows the links already write
    (``signal`` ``rule:<id>`` on ``transfer.auto_link``, ``transfer.absorb``
    and ``merge.create``) since the rule was created. A transfer since
    unlinked, an absorbed row since taken back and an unmerged split entry
    are left out."""
    from purser.models import AuditLog, Merge

    signal = f"rule:{rule.id}"
    found: list[dict[str, Any]] = []
    rows = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.action.in_(_LINK_ACTIONS),
            AuditLog.at >= rule.created_at,
            AuditLog.kind == "change",
        )
        .order_by(AuditLog.seq.desc().nulls_last(), AuditLog.at.desc())
    )
    for row in rows:
        after = (row.before_after or {}).get("after") or {}
        if after.get("signal") != signal or row.entity_id is None:
            continue
        if row.action == "merge.create":
            merge = session.get(Merge, row.entity_id)
            if merge is None or merge.unmerged_at is not None:
                continue
            record_ids = [uuid.UUID(str(i)) for i in after.get("row_ids") or []]
            record = session.get(Transaction, record_ids[0]) if record_ids else None
            found.append(
                {
                    "kind": "split",
                    "merge_id": str(merge.id),
                    "transaction_id": str(record.id) if record else None,
                    "date": record.date.isoformat() if record else None,
                    "amount": after.get("amount"),
                    "linked_at": row.at.isoformat(),
                }
            )
        else:
            transfer = session.get(Transaction, row.entity_id)
            if transfer is None or transfer.status not in ("pending", "posted"):
                continue
            if transfer.superseded_by is not None:
                continue
            if row.action == "transfer.absorb":
                absorbed = session.get(Transaction, uuid.UUID(str(after.get("absorbed_id"))))
                if absorbed is None or absorbed.superseded_by != transfer.id:
                    continue
            found.append(
                {
                    "kind": "absorb" if row.action == "transfer.absorb" else "merge",
                    "transaction_id": str(transfer.id),
                    "merge_id": None,
                    "date": transfer.date.isoformat(),
                    "amount": after.get("amount"),
                    "linked_at": row.at.isoformat(),
                }
            )
        if len(found) >= limit:
            break
    return found
