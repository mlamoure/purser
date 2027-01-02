"""Tags on transactions and split lines (issue #1728, decision 510, DESIGN §4.9).

A tag is a label a person or an agent puts on a transaction beside its
category. It changes no balance, no category total and no budget. A row takes
several, and so does each line of a split: a tag on the transaction covers
every line, one on a line covers that line's amount.

A transaction's tags are kept as its memo is (``purser.memos``): by the row's
public identity (``stable_id``), outside the posted guard, so tagging a posted
row writes no correction and the tags follow the row through its revisions.
Where a row of another identity supersedes this one, the survivor takes the
tags it does not have (``carry``), each remembering what brought it, and the
undo takes exactly those off again (``give_back``).

A split line's tags are on the line's posting, in a table of their own. Every
writer that makes a row's postings from ``core.PostingSpec`` carries them.

A schedule and a ``rename`` rule have tags of their own, which they only ever
add. A schedule's go on a planned payment when it is made (``from_schedule``),
so entering it adds nothing again and a match carries what is left on it. A
rule's go on when it runs (``from_rules``). A file import puts the file's tags
on the transactions it makes (``from_import``).

What a person or an agent takes off a transaction is kept
(``TransactionTagOff``), and only a person or an agent puts it back: whatever
else adds tags leaves those out.
"""

import difflib
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    func,
    literal,
    null,
    or_,
    select,
    text,
    union,
)
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from purser.core.qif import MAX_TAG_NAME
from purser.core.search_query import fold
from purser.db import id_in
from purser.ledger.errors import LedgerError, NotFoundError
from purser.lineage import chain_head_clause
from purser.models import (
    Account,
    Posting,
    PostingTag,
    Rule,
    Schedule,
    ScheduleLine,
    Tag,
    Transaction,
    TransactionTag,
    TransactionTagOff,
    rule_tags,
    schedule_line_tags,
    schedule_tags,
)

# The order the picker shows them in, and a new tag takes them in. The hues
# are the Investments charts' asset classes (frontend/src/index.css).
COLORS = ("grey", "blue", "teal", "green", "olive", "amber", "rust", "pink")
ACTION = "transaction.tags"
_UUIDS = ARRAY(PG_UUID(as_uuid=True))

# One row's tags as its audit row and History say them.
Snapshot = dict[str, Any]


class TagExistsError(LedgerError):
    """A name another tag already has -> 409 at the API layer."""


class TagNotFoundError(NotFoundError):
    """A path names a tag that is not there -> 404 at the API layer."""


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _order(tag: Tag) -> tuple[str, uuid.UUID]:
    """The order a transaction's tags are listed in."""
    return tag.name.casefold(), tag.id


def ordered(tags: Iterable[Tag]) -> list[Tag]:
    return sorted(tags, key=_order)


def _all(session: Session) -> list[Tag]:
    return sorted(session.scalars(select(Tag)), key=_order)


def _live() -> ColumnElement[bool]:
    """SQL: a ``transactions`` row the ledger holds now."""
    from purser.voids import voided_clause

    return and_(
        Transaction.status != "void",
        Transaction.superseded_by.is_(None),
        Transaction.is_reversal.is_(False),
        chain_head_clause(),
        ~voided_clause(),
    )


def _carrying(tag_ids: Collection[uuid.UUID] | None = None) -> Any:
    """SQL: ``(tag_id, tx_id)`` of the live rows with a tag, on the
    transaction or on a line of it, once each."""
    own = (
        select(TransactionTag.tag_id.label("tag_id"), Transaction.id.label("tx_id"))
        .join(Transaction, Transaction.stable_id == TransactionTag.stable_id)
        .where(_live())
    )
    lines = (
        select(PostingTag.tag_id.label("tag_id"), Transaction.id.label("tx_id"))
        .join(Posting, Posting.id == PostingTag.posting_id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(_live())
    )
    if tag_ids is not None:
        own = own.where(id_in(TransactionTag.tag_id, tag_ids))
        lines = lines.where(id_in(PostingTag.tag_id, tag_ids))
    return union(own, lines).subquery("carrying")


def counts(session: Session, tag_ids: Collection[uuid.UUID] | None = None) -> dict[uuid.UUID, int]:
    """Transactions with each tag, on the transaction or on a line of it.
    A scheduled one that has not happened is not one yet."""
    carrying = _carrying(tag_ids)
    found = session.execute(
        select(carrying.c.tag_id, func.count())
        .join(Transaction, Transaction.id == carrying.c.tx_id)
        .where(or_(Transaction.status != "expected", Transaction.schedule_id.is_(None)))
        .group_by(carrying.c.tag_id)
    )
    return {tag_id: count for tag_id, count in found}


@dataclass(frozen=True)
class Uses:
    """What one tag is on."""

    transactions: int = 0
    schedules: int = 0  # not ended, on the schedule or on a line of it
    rules: int = 0  # not deleted


def uses(session: Session, tag_ids: Collection[uuid.UUID] | None = None) -> dict[uuid.UUID, Uses]:
    """What each tag is on; a tag on nothing is left out."""
    on_schedule = union(
        select(schedule_tags.c.tag_id, schedule_tags.c.schedule_id),
        select(schedule_line_tags.c.tag_id, ScheduleLine.schedule_id).join(
            ScheduleLine, ScheduleLine.id == schedule_line_tags.c.line_id
        ),
    ).subquery()
    schedules = (
        select(on_schedule.c.tag_id, func.count())
        .join(Schedule, Schedule.id == on_schedule.c.schedule_id)
        .where(Schedule.status != "ended")
        .group_by(on_schedule.c.tag_id)
    )
    rules = (
        select(rule_tags.c.tag_id, func.count())
        .join(Rule, Rule.id == rule_tags.c.rule_id)
        .where(Rule.state != "archived")
        .group_by(rule_tags.c.tag_id)
    )
    if tag_ids is not None:
        schedules = schedules.where(id_in(on_schedule.c.tag_id, tag_ids))
        rules = rules.where(id_in(rule_tags.c.tag_id, tag_ids))
    found: list[dict[uuid.UUID, int]] = [
        counts(session, tag_ids),
        {tag_id: n for tag_id, n in session.execute(schedules)},
        {tag_id: n for tag_id, n in session.execute(rules)},
    ]
    return {t: Uses(*(by.get(t, 0) for by in found)) for t in set().union(*found)}


def listed(session: Session) -> list[tuple[Tag, Uses]]:
    """Every tag with what it is on, the most used on transactions first."""
    used = uses(session)
    return sorted(
        ((t, used.get(t.id, Uses())) for t in _all(session)), key=lambda x: -x[1].transactions
    )


def get(session: Session, tag_id: uuid.UUID) -> Tag:
    tag = session.get(Tag, tag_id)
    if tag is None:
        raise TagNotFoundError(f"tag {tag_id} not found")
    return tag


def lock(session: Session) -> None:
    """One change of the list at a time: names stay unique, and a new tag's
    color is the next one."""
    session.execute(text("LOCK TABLE tags IN SHARE ROW EXCLUSIVE MODE"))


def _name(session: Session, name: str, *, keeping: Tag | None = None) -> str:
    """The stored form of a new name, refused when another tag has it."""
    wanted = " ".join(name.split())
    if not wanted:
        raise LedgerError("Enter a name for the tag.")
    if len(wanted) > MAX_TAG_NAME:
        raise LedgerError(
            f"a tag's name is longer than {MAX_TAG_NAME:,} characters ({wanted[:40]}...)"
        )
    taken = session.scalar(select(Tag).where(func.lower(Tag.name) == func.lower(wanted)))
    if taken is not None and taken is not keeping:
        raise TagExistsError(f"There is already a tag named “{taken.name}”.")
    return wanted


def _color(color: str) -> str:
    if color not in COLORS:
        raise LedgerError(f"{color!r} is not a tag color; use {', '.join(COLORS)}")
    return color


def _colors(session: Session) -> Counter[str]:
    """How many tags have each color."""
    return Counter(session.scalars(select(Tag.color)))


def _next_color(used: Counter[str]) -> str:
    return min(COLORS, key=lambda color: (used[color], COLORS.index(color)))


def _shape(tag: Tag) -> dict[str, Any]:
    return {"name": tag.name, "color": tag.color, "description": tag.description}


def _record_tag(
    session: Session,
    what: str,
    tag: Tag,
    token_id: uuid.UUID | None,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    from purser import audit

    audit.record(
        session,
        actor_token_id=token_id,
        action=f"tag.{what}",
        entity_type="tag",
        entity_id=tag.id,
        before=before,
        after=after,
    )


def create(
    session: Session,
    *,
    name: str,
    color: str | None,
    description: str | None,
    token_id: uuid.UUID | None,
) -> Tag:
    """A new tag; with no color it takes the next one (the first in order
    among those the fewest tags have)."""
    lock(session)
    tag = Tag(
        name=_name(session, name),
        color=_color(color) if color is not None else _next_color(_colors(session)),
        description=(description or "").strip() or None,
    )
    session.add(tag)
    session.flush()
    _record_tag(session, "create", tag, token_id, None, _shape(tag))
    return tag


def create_many(
    session: Session, new: Sequence[tuple[str, str | None]], *, token_id: uuid.UUID | None
) -> list[Tag]:
    """A tag for each ``(name, description)`` an import's file names, in their
    order, each in the next color. No tag has one of these names: the caller
    holds the list (``lock``) and read it."""
    used = _colors(session) if new else Counter()
    made = []
    for name, description in new:
        color = _next_color(used)
        used[color] += 1
        made.append(Tag(name=name, color=color, description=description))
    session.add_all(made)
    session.flush()
    for tag in made:
        _record_tag(session, "create", tag, token_id, None, _shape(tag))
    return made


def update(
    session: Session, tag_id: uuid.UUID, *, changes: dict[str, Any], token_id: uuid.UUID | None
) -> Tag:
    """Rename, recolor or describe a tag; ``changes`` has only what changes.
    An empty or null description removes it."""
    from purser import suggestions

    lock(session)
    tag = get(session, tag_id)
    before = _shape(tag)
    if changes.get("name") is not None:
        tag.name = _name(session, changes["name"], keeping=tag)
    if changes.get("color") is not None:
        tag.color = _color(changes["color"])
    if "description" in changes:
        tag.description = (changes["description"] or "").strip() or None
    session.flush()
    if tag.name != before["name"]:
        suggestions.follow_tag(session, tag.id, tag)
    if (after := _shape(tag)) != before:
        _record_tag(session, "update", tag, token_id, before, after)
    return tag


def merge(
    session: Session, tag_id: uuid.UUID, *, into_id: uuid.UUID, token_id: uuid.UUID | None
) -> Uses:
    """Put ``into`` on everything ``tag_id`` is on, then delete ``tag_id``.
    Returns what it was on."""
    from purser import suggestions

    lock(session)
    into = session.get(Tag, into_id)
    # The cards before the tag, as accepting one takes them.
    suggestions.follow_tag(session, tag_id, into)
    tag = _claimed(session, tag_id)
    if tag_id == into_id:
        raise LedgerError("Choose another tag to merge this one into.")
    if into is None:
        raise LedgerError("The tag to merge into no longer exists.")
    moved = uses(session, [tag.id]).get(tag.id, Uses())
    with (
        _Changes(session, _rows_with(session, tag), token_id, {"merged": [tag.name, into.name]}),
        _OwnerChanges(session, tag, token_id, "tag_merged"),
    ):
        for table, key in ((TransactionTag, "stable_id"), (PostingTag, "posting_id")):
            owner = getattr(table, key)
            columns, values = [key, "tag_id"], [owner, literal(into.id, PG_UUID(as_uuid=True))]
            if table is TransactionTag:
                columns.append("carried")
                values.append(TransactionTag.carried)
            session.execute(
                pg_insert(table)
                .from_select(columns, select(*values).where(table.tag_id == tag.id))
                .on_conflict_do_nothing()
            )
        _merge_off(session, tag, into)
        for links in (schedule_tags, schedule_line_tags, rule_tags):
            owned = links.c[0]
            session.execute(
                pg_insert(links)
                .from_select(
                    [owned.name, "tag_id"],
                    select(owned, literal(into.id, PG_UUID(as_uuid=True))).where(
                        links.c.tag_id == tag.id
                    ),
                )
                .on_conflict_do_nothing()
            )
        _delete(session, tag)
    after = {"into": {"id": str(into.id), "name": into.name}, **asdict(moved)}
    _record_tag(session, "merge", tag, token_id, _shape(tag), after)
    return moved


def _merge_off(session: Session, tag: Tag, into: Tag) -> None:
    """What somebody took ``tag`` off stays without ``into``, unless it has
    that one; called once ``into`` is where ``tag`` was."""
    off, has = TransactionTagOff, select(TransactionTag.stable_id)
    has = has.where(TransactionTag.tag_id == into.id)
    moved = pg_insert(off).from_select(
        ["stable_id", "tag_id", "from_line", "carried"],
        select(
            off.stable_id, literal(into.id, PG_UUID(as_uuid=True)), off.from_line, off.carried
        ).where(off.tag_id == tag.id),
    )
    session.execute(
        moved.on_conflict_do_update(
            index_elements=["stable_id", "tag_id"],
            # What somebody did to the transaction itself outlasts an undo.
            set_={"from_line": moved.excluded.from_line, "carried": moved.excluded.carried},
            where=and_(
                func.cardinality(off.carried) > 0, func.cardinality(moved.excluded.carried) == 0
            ),
        )
    )
    session.execute(
        delete(off)
        .where(off.tag_id == into.id, off.stable_id.in_(has))
        .execution_options(synchronize_session=False)
    )


def remove(session: Session, tag_id: uuid.UUID, *, token_id: uuid.UUID | None) -> Uses:
    """Delete a tag and take it off everything it is on. A rule that did
    nothing but add it is deleted with it. Returns what it was on."""
    from purser import rules, suggestions

    lock(session)
    suggestions.follow_tag(session, tag_id, None)
    tag = _claimed(session, tag_id)
    lost = uses(session, [tag.id]).get(tag.id, Uses())
    with (
        _Changes(session, _rows_with(session, tag), token_id, {"deleted": tag.name}),
        _OwnerChanges(session, tag, token_id, "tag_deleted"),
    ):
        rules.archive_emptied(session, tag, actor_token_id=token_id)
        _delete(session, tag)
    _record_tag(session, "delete", tag, token_id, _shape(tag), asdict(lost))
    return lost


def _claimed(session: Session, tag_id: uuid.UUID) -> Tag:
    """The tag, locked so no write can put it on a row while it goes."""
    tag = session.scalar(select(Tag).where(Tag.id == tag_id).with_for_update())
    if tag is None:
        raise TagNotFoundError(f"tag {tag_id} not found")
    return tag


def _delete(session: Session, tag: Tag) -> None:
    """It goes off everything with it (ON DELETE CASCADE)."""
    session.execute(
        delete(Tag).where(Tag.id == tag.id).execution_options(synchronize_session=False)
    )
    session.expunge(tag)


class _OwnerChanges:
    """Audits the schedules and rules whose tags the block changed, and has
    the loaded ones read their tags again: they are written in SQL."""

    def __init__(self, session: Session, tag: Tag, token_id: uuid.UUID | None, reason: str) -> None:
        self.session, self.tag, self.token_id, self.reason = session, tag, token_id, reason

    def __enter__(self) -> None:
        on_line = select(ScheduleLine.schedule_id).join(ScheduleLine.tags)
        self.owners: list[tuple[str, Schedule | Rule]] = [
            *(
                ("schedule", owner)
                for owner in self.session.scalars(
                    select(Schedule).where(
                        or_(
                            Schedule.tags.any(Tag.id == self.tag.id),
                            Schedule.id.in_(on_line.where(Tag.id == self.tag.id)),
                        )
                    )
                )
            ),
            *(
                ("rule", owner)
                for owner in self.session.scalars(
                    select(Rule).where(Rule.tags.any(Tag.id == self.tag.id))
                )
            ),
        ]
        self.before = [self._said(owner) for _, owner in self.owners]

    def _said(self, owner: Schedule | Rule) -> dict[str, Any]:
        said: dict[str, Any] = {"tags": [t.name for t in ordered(owner.tags)]}
        if isinstance(owner, Schedule) and any(line.tags for line in owner.lines):
            said["line_tags"] = [[t.name for t in ordered(line.tags)] for line in owner.lines]
        return said

    def __exit__(self, kind: object, *_: object) -> None:
        from purser import audit

        if kind is not None:
            return
        for item in list(self.session.identity_map.values()):
            if isinstance(item, Schedule | ScheduleLine | Rule):
                self.session.expire(item, ["tags"])
        for (entity, owner), before in zip(self.owners, self.before, strict=True):
            audit.record(
                self.session,
                actor_token_id=self.token_id,
                action=f"{entity}.update",
                entity_type=entity,
                entity_id=owner.id,
                before=before,
                after={**self._said(owner), "reason": self.reason},
            )


def _rows_with(session: Session, tag: Tag) -> list[uuid.UUID]:
    return list(session.scalars(select(_carrying([tag.id]).c.tx_id)))


# ---------------------------------------------------------------------------
# Naming a tag
# ---------------------------------------------------------------------------


def resolve(session: Session, refs: Iterable[str], *, to_write: bool = True) -> list[Tag]:
    """The existing tags ``refs`` name, each an id or a name in any case, in
    the order a row lists them. A name no tag has is refused with the nearest
    ones: creating a tag is a call of its own. ``to_write`` holds them, so
    none is merged or deleted before the caller's write is done."""
    known = _all(session)
    by_id = {str(t.id): t for t in known}
    by_name = {t.name.lower(): t for t in known}
    found: dict[uuid.UUID, Tag] = {}
    for ref in refs:
        wanted = " ".join(ref.split())
        tag = by_id.get(wanted.lower()) or by_name.get(wanted.lower())
        if tag is None:
            raise LedgerError(_unknown(wanted, known))
        found[tag.id] = tag
    if to_write and found and len(by_ids(session, found, hold=True)) != len(found):
        raise LedgerError("One of these tags was just deleted. Read the tags again.")
    return sorted(found.values(), key=_order)


def find(session: Session, ref: str | None) -> Tag | None:
    """The tag a read is limited to, by id or name; None when none is given."""
    return None if ref is None else resolve(session, [ref], to_write=False)[0]


def _unknown(wanted: str, known: Sequence[Tag]) -> str:
    try:
        uuid.UUID(wanted)
    except ValueError:
        pass
    else:
        return f"tag {wanted} not found"
    names = {t.name.lower(): t.name for t in known}
    near = [names[n] for n in difflib.get_close_matches(wanted.lower(), names, n=3)]
    typed = fold(wanted)
    near += [t.name for t in known if typed and typed in fold(t.name) and t.name not in near]
    said = f"There is no tag named “{wanted}”."
    if near:
        said += f" The nearest: {', '.join(f'“{name}”' for name in near[:3])}."
    return said


def named(session: Session, value: str) -> list[uuid.UUID]:
    """The tags ``tag:value`` finds in the search text: the one with exactly
    that name, else those whose folded name is or contains it."""
    known = _all(session)
    exact = [t.id for t in known if t.name.lower() == value.strip().lower()]
    if exact:
        return exact
    typed = fold(value)
    if not typed:
        return []
    whole = [t.id for t in known if fold(t.name) == typed]
    return whole or [t.id for t in known if typed in fold(t.name)]


def by_ids(session: Session, tag_ids: Collection[uuid.UUID], *, hold: bool = False) -> list[Tag]:
    """Those of these tags that exist. ``hold`` keeps them from being merged
    or deleted before the caller's write is done."""
    if not tag_ids:
        return []
    found = select(Tag).where(id_in(Tag.id, tag_ids)).order_by(Tag.id)
    if hold:
        found = found.with_for_update(read=True, key_share=True)
    return list(session.scalars(found))


def leg_clause(tag_id: uuid.UUID | None, legs: Any) -> ColumnElement[bool]:
    """SQL: the enclosing query's row has one of ``legs`` (a test of its
    postings' ``Account``) that the tag covers: the transaction has it, or that line
    does. With no tag, one that no tag covers. So the rows a report by tag
    counts under a category are the rows listed for the two together."""
    own = select(TransactionTag.stable_id)
    lines = select(PostingTag.posting_id)
    if tag_id is None:
        # Nearly every row: tested row by row, not by building the whole set.
        bare = (
            select(Posting.id)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == Transaction.id, legs, Posting.id.not_in(lines))
            .correlate(Transaction)
        )
        return and_(Transaction.stable_id.not_in(own), bare.exists())
    covered = or_(
        Transaction.stable_id.in_(own.where(TransactionTag.tag_id == tag_id)),
        Posting.id.in_(lines.where(PostingTag.tag_id == tag_id)),
    )
    return Transaction.id.in_(
        select(Posting.transaction_id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(legs, covered)
    )


def tagged_clause(tag_ids: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """SQL: the enclosing query's row has one of these tags, on the
    transaction or on a line of it."""
    return or_(
        Transaction.stable_id.in_(
            select(TransactionTag.stable_id).where(id_in(TransactionTag.tag_id, tag_ids))
        ),
        Transaction.id.in_(
            select(Posting.transaction_id)
            .join(PostingTag, PostingTag.posting_id == Posting.id)
            .where(id_in(PostingTag.tag_id, tag_ids))
        ),
    )


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PageTags:
    """The tags of a page's rows, read at once."""

    own: dict[uuid.UUID, list[Tag]]  # by stable id
    lines: dict[uuid.UUID, list[Tag]]  # by posting id

    def of(self, tx: Transaction) -> list[Tag]:
        return self.own.get(tx.stable_id, [])

    def of_lines(self, tx: Transaction) -> list[Tag]:
        """The tags only ``tx``'s split lines have, once each."""
        own = {t.id for t in self.of(tx)}
        found = {
            t.id: t
            for p in (tx.postings if tx.split_account_id is not None else ())
            for t in self.lines.get(p.id, ())
            if t.id not in own
        }
        return sorted(found.values(), key=_order)


def tags_for(session: Session, rows: Collection[Transaction]) -> PageTags:
    """The tags of ``rows`` and of their split lines, in two queries."""
    own: dict[uuid.UUID, list[Tag]] = {}
    if rows:
        for stable_id, tag in session.execute(
            select(TransactionTag.stable_id, Tag)
            .join(Tag, Tag.id == TransactionTag.tag_id)
            .where(id_in(TransactionTag.stable_id, list({t.stable_id for t in rows})))
        ):
            own.setdefault(stable_id, []).append(tag)
    for tags in own.values():
        tags.sort(key=_order)
    postings = [p.id for t in rows if t.split_account_id is not None for p in t.postings]
    return PageTags(own, line_tags(session, postings))


def line_tags(session: Session, posting_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, list[Tag]]:
    """The tags on these postings, by posting."""
    found: dict[uuid.UUID, list[Tag]] = {}
    if posting_ids:
        for posting_id, tag in session.execute(
            select(PostingTag.posting_id, Tag)
            .join(Tag, Tag.id == PostingTag.tag_id)
            .where(id_in(PostingTag.posting_id, posting_ids))
        ):
            found.setdefault(posting_id, []).append(tag)
    for tags in found.values():
        tags.sort(key=_order)
    return found


def names(session: Session, tx_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, dict[str, list[str]]]:
    """What an agent reads on each of these rows: ``tags``, the names of the
    transaction's own, and ``line_tags``, of those only its lines have. A key
    with none is left out."""
    out = {}
    for tx_id, said in snapshots(session, tx_ids).items():
        own = [t["name"] for t in said["tags"]]
        lines = {t["name"] for line in said.get("lines", []) for t in line["tags"]} - set(own)
        shown = {"tags": own, "line_tags": sorted(lines, key=str.casefold)}
        out[tx_id] = {key: found for key, found in shown.items() if found}
    return out


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def snapshots(session: Session, tx_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Snapshot]:
    """``{row: its tags and its lines' tags}`` as the audit log keeps them."""
    out: dict[uuid.UUID, Snapshot] = {tx_id: {"tags": []} for tx_id in tx_ids}
    if not out:
        return out

    def said(tag: Tag) -> dict[str, str]:
        return {"id": str(tag.id), "name": tag.name}

    own = session.execute(
        select(Transaction.id, Tag)
        .join(TransactionTag, TransactionTag.stable_id == Transaction.stable_id)
        .join(Tag, Tag.id == TransactionTag.tag_id)
        .where(id_in(Transaction.id, out))
    ).all()
    for tx_id, tag in sorted(own, key=lambda found: _order(found[1])):
        out[tx_id]["tags"].append(said(tag))
    on_lines = session.execute(
        select(Posting.transaction_id, Posting, Account.path, Tag)
        .join(PostingTag, PostingTag.posting_id == Posting.id)
        .join(Tag, Tag.id == PostingTag.tag_id)
        .join(Account, Account.id == Posting.account_id)
        .where(id_in(Posting.transaction_id, out))
    ).all()
    lines: dict[uuid.UUID, dict[str, Any]] = {}
    for tx_id, posting, path, tag in sorted(on_lines, key=lambda f: (str(f[1].id), _order(f[3]))):
        line = lines.get(posting.id)
        if line is None:
            line = {"line": str(path), "amount": str(posting.amount), "tags": []}
            lines[posting.id] = line
            out[tx_id].setdefault("lines", []).append(line)
        line["tags"].append(said(tag))
    return out


def record(
    session: Session,
    row_id: uuid.UUID,
    before: Snapshot,
    after: Snapshot,
    token_id: uuid.UUID | None,
    why: dict[str, Any] | None = None,
) -> None:
    """The ``transaction.tags`` audit row History reads. ``why`` names a
    cause other than a person or an agent choosing the tags."""
    from purser import audit

    audit.record(
        session,
        actor_token_id=token_id,
        action=ACTION,
        entity_type="transaction",
        entity_id=row_id,
        before=before,
        after={**after, **(why or {})},
    )


class _Changes:
    """Writes one audit row per row whose tags the block changed."""

    def __init__(
        self,
        session: Session,
        tx_ids: Collection[uuid.UUID],
        token_id: uuid.UUID | None,
        why: dict[str, Any] | None = None,
    ) -> None:
        self.session, self.tx_ids, self.token_id, self.why = session, tx_ids, token_id, why
        self.changed = 0

    def __enter__(self) -> "_Changes":
        self.before = snapshots(self.session, self.tx_ids)
        return self

    def __exit__(self, kind: object, *_: object) -> None:
        from purser import audit

        if kind is not None:
            return
        _expire_line_tags(self.session)
        after = snapshots(self.session, self.tx_ids)
        changes = [
            (tx_id, was, {**after[tx_id], **(self.why or {})})
            for tx_id, was in self.before.items()
            if after[tx_id] != was
        ]
        self.changed = len(changes)
        audit.record_many(
            self.session,
            actor_token_id=self.token_id,
            action=ACTION,
            entity_type="transaction",
            changes=changes,
        )


def _expire_line_tags(session: Session) -> None:
    """Loaded postings read their tags again: they were written in SQL."""
    for item in list(session.identity_map.values()):
        if isinstance(item, Posting):
            session.expire(item, ["tag_links"])


def _put(session: Session, stable_ids: Sequence[uuid.UUID], tags: Sequence[Tag]) -> None:
    if stable_ids and tags:
        session.execute(
            pg_insert(TransactionTag)
            .from_select(
                ["stable_id", "tag_id"],
                select(func.unnest(literal(list(stable_ids), _UUIDS)).label("stable_id"), Tag.id)
                .select_from(Tag)
                .where(Tag.id.in_([t.id for t in tags])),
            )
            .on_conflict_do_nothing()
        )


def _note_off(session: Session, taken: Any) -> None:
    """Keep that a person or an agent took these tags off: ``taken`` selects
    the ``(stable_id, tag_id)`` of each, once."""
    session.execute(
        pg_insert(TransactionTagOff)
        .from_select(["stable_id", "tag_id"], taken)
        .on_conflict_do_update(
            index_elements=["stable_id", "tag_id"], set_={"from_line": False, "carried": []}
        )
    )


def _put_back(session: Session, stable_ids: Collection[uuid.UUID], tags: Sequence[Tag]) -> None:
    """A person or an agent puts these tags on: they are no longer off."""
    if tags:
        session.execute(
            delete(TransactionTagOff)
            .where(
                id_in(TransactionTagOff.stable_id, stable_ids),
                TransactionTagOff.tag_id.in_([t.id for t in tags]),
            )
            .execution_options(synchronize_session=False)
        )


def _off(session: Session, stable_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, set[uuid.UUID]]:
    """The tags somebody took off each of these transactions."""
    found: dict[uuid.UUID, set[uuid.UUID]] = {}
    if stable_ids:
        for stable_id, tag_id in session.execute(
            select(TransactionTagOff.stable_id, TransactionTagOff.tag_id).where(
                id_in(TransactionTagOff.stable_id, stable_ids)
            )
        ):
            found.setdefault(stable_id, set()).add(tag_id)
    return found


def not_off(
    session: Session,
    tx: Transaction,
    lines: Sequence[tuple[uuid.UUID, ...]],
    *,
    entry: Transaction | None = None,
) -> list[tuple[uuid.UUID, ...]]:
    """The tags of each line, without those somebody took off ``tx``.
    ``entry``: whose own lines they are. A tag that is off it as a whole and
    on one of its lines was moved to that line, so it stays there."""
    if not any(lines):
        return list(lines)
    found = _off(session, [tx.stable_id, *([entry.stable_id] if entry is not None else [])])
    off = found.get(tx.stable_id, set())
    if entry is not None:
        off = off - found.get(entry.stable_id, set())
    return [tuple(t for t in tag_ids if t not in off) for tag_ids in lines]


def off_whole(session: Session, tx: Transaction) -> set[uuid.UUID]:
    """The tags somebody took off ``tx`` itself, not off one of its lines."""
    off = TransactionTagOff
    return set(
        session.scalars(
            select(off.tag_id).where(off.stable_id == tx.stable_id, off.from_line.is_(False))
        )
    )


def set_tags(
    session: Session, *, tx: Transaction, tags: Sequence[Tag], token_id: uuid.UUID | None
) -> bool:
    """Make ``tags`` the tags of the live row ``tx`` itself; its lines keep
    theirs. No correction, whatever the row's status. Returns whether
    anything changed; a call that changes nothing writes nothing."""
    if tx.status == "void" or tx.superseded_by is not None:
        raise LedgerError(
            f"transaction {tx.stable_id} is no longer live; set the tags on the row it became"
        )
    gone = (
        TransactionTag.stable_id == tx.stable_id,
        TransactionTag.tag_id.not_in([t.id for t in tags]),
    )
    with _Changes(session, [tx.id], token_id) as changes:
        _note_off(session, select(TransactionTag.stable_id, TransactionTag.tag_id).where(*gone))
        session.execute(delete(TransactionTag).where(*gone))
        _put(session, [tx.stable_id], tags)
        _put_back(session, [tx.stable_id], tags)
    return changes.changed > 0


def set_line_tags(
    session: Session,
    *,
    tx_id: uuid.UUID,
    lines: Mapping[uuid.UUID, Collection[uuid.UUID]],
    token_id: uuid.UUID | None,
    chosen: bool = True,
) -> None:
    """Make these the tags of these lines of split ``tx_id``, by posting. A
    tag that went from one line to another is audited as ``moved``.
    ``chosen``: by a person or an agent, so a tag the transaction has nowhere
    any more is kept as taken off."""
    was = {p: {t.id: t for t in found} for p, found in line_tags(session, list(lines)).items()}
    gone = {t: tag for p, had in was.items() for t, tag in had.items() if t not in lines[p]}
    new = {t for p, ids in lines.items() for t in ids if t not in was.get(p, {})}
    if not gone and not new:
        return
    before = snapshots(session, [tx_id])[tx_id]
    session.execute(delete(PostingTag).where(id_in(PostingTag.posting_id, list(lines))))
    rows = [{"posting_id": p, "tag_id": t} for p, ids in lines.items() for t in ids]
    if rows:
        session.execute(pg_insert(PostingTag).values(rows))
    _expire_line_tags(session)
    moved = [tag.name for tag in sorted((gone[t] for t in gone.keys() & new), key=_order)]
    after = snapshots(session, [tx_id])[tx_id]
    record(session, tx_id, before, after, token_id, {"moved": moved} if moved else None)
    _note_lines(session, tx_id, before, after, chosen=chosen)


def _note_lines(
    session: Session, row_id: uuid.UUID, before: Snapshot, after: Snapshot, *, chosen: bool
) -> None:
    """A tag back on a line is no longer off. One the lines had and the
    transaction has nowhere any more is, when somebody chose the lines (``chosen``)."""

    def on(was: Snapshot) -> set[str]:
        return {t["id"] for line in was.get("lines", []) for t in line["tags"]}

    off = TransactionTagOff
    stable_id = session.get_one(Transaction, row_id).stable_id
    if put := [uuid.UUID(t) for t in on(after) - on(before)]:
        session.execute(
            delete(off)
            .where(off.stable_id == stable_id, off.from_line, off.tag_id.in_(put))
            .execution_options(synchronize_session=False)
        )
    gone = on(before) - on(after) - {t["id"] for t in after["tags"]}
    if chosen and gone:
        new = [{"stable_id": stable_id, "tag_id": uuid.UUID(t), "from_line": True} for t in gone]
        session.execute(pg_insert(off).values(new).on_conflict_do_nothing())


def record_line_changes(
    session: Session,
    row_id: uuid.UUID,
    before: Snapshot,
    token_id: uuid.UUID | None,
    why: dict[str, Any] | None = None,
    *,
    chosen: bool = False,
) -> None:
    """After a write that replaced a split's lines: audit the tags that came
    or went with them. A tag that stayed, on whichever line, changed nothing.
    ``chosen`` as in ``set_line_tags``."""

    def on_lines(was: Snapshot) -> Counter[str]:
        return Counter(t["id"] for line in was.get("lines", []) for t in line["tags"])

    after = snapshots(session, [row_id])[row_id]
    if on_lines(before) != on_lines(after):
        record(session, row_id, before, after, token_id, why)
        _note_lines(session, row_id, before, after, chosen=chosen)


def _taggable(row_ids: Collection[uuid.UUID]) -> ColumnElement[bool]:
    return and_(
        id_in(Transaction.id, row_ids),
        Transaction.status != "void",
        Transaction.superseded_by.is_(None),
    )


def taggable(session: Session, row_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Which of these rows take tags: all but those voided while pending."""
    return set(session.scalars(select(Transaction.id).where(_taggable(row_ids))))


def shares(session: Session, row_ids: Collection[uuid.UUID]) -> tuple[int, list[tuple[Tag, int]]]:
    """How many of these rows take tags, and how many of those have each tag on
    the transaction itself, by name. A tag only on lines is listed with what is
    left: fewer than the rows, none if need be."""
    rows = select(Transaction.id, Transaction.stable_id).where(_taggable(row_ids)).cte("rows")
    held = union(
        select(TransactionTag.tag_id.label("tag_id"), rows.c.id.label("tx_id")).join(
            rows, rows.c.stable_id == TransactionTag.stable_id
        ),
        select(PostingTag.tag_id, null())
        .join(Posting, Posting.id == PostingTag.posting_id)
        .join(rows, rows.c.id == Posting.transaction_id),
    ).subquery("held")
    found = session.execute(
        select(Tag, func.count(held.c.tx_id)).join(held, held.c.tag_id == Tag.id).group_by(Tag.id)
    )
    return (
        session.scalar(select(func.count()).select_from(rows)) or 0,
        sorted(((tag, count) for tag, count in found), key=lambda share: _order(share[0])),
    )


def change_many(
    session: Session,
    row_ids: Collection[uuid.UUID],
    *,
    add: Sequence[Tag],
    remove: Sequence[Tag],
    token_id: uuid.UUID | None,
) -> int:
    """Take ``remove`` off each of these rows and its lines, then put ``add``
    on the row itself; its lines keep theirs. One voided while pending is
    passed over. Returns how many rows changed."""
    rows = session.execute(
        select(Transaction.id, Transaction.stable_id)
        .where(_taggable(row_ids))
        .order_by(Transaction.stable_id)
    ).all()
    stable = {row_id: stable_id for row_id, stable_id in rows}
    with _Changes(session, stable, token_id) as changes:
        if remove:
            gone = [t.id for t in remove]
            _note_off(
                session,
                union(
                    select(TransactionTag.stable_id, TransactionTag.tag_id).where(
                        id_in(TransactionTag.stable_id, list(stable.values())),
                        TransactionTag.tag_id.in_(gone),
                    ),
                    select(Transaction.stable_id, PostingTag.tag_id)
                    .join(Posting, Posting.transaction_id == Transaction.id)
                    .join(PostingTag, PostingTag.posting_id == Posting.id)
                    .where(id_in(Transaction.id, list(stable)), PostingTag.tag_id.in_(gone)),
                ),
            )
            session.execute(
                delete(TransactionTag).where(
                    id_in(TransactionTag.stable_id, list(stable.values())),
                    TransactionTag.tag_id.in_(gone),
                )
            )
            session.execute(
                delete(PostingTag)
                .where(
                    PostingTag.posting_id.in_(
                        select(Posting.id).where(id_in(Posting.transaction_id, list(stable)))
                    ),
                    PostingTag.tag_id.in_(gone),
                )
                .execution_options(synchronize_session=False)
            )
        _put(session, list(stable.values()), add)
        _put_back(session, list(stable.values()), add)
    return changes.changed


# ---------------------------------------------------------------------------
# Following a row
# ---------------------------------------------------------------------------


def _carried_by(reason: dict[str, str]) -> Any:
    return array([uuid.UUID(value) for value in reason.values()], type_=PG_UUID(as_uuid=True))


def carried_from(source: Transaction, reason: dict[str, str]) -> dict[str, str]:
    """What the audit row of a carried tag says."""
    why = {"carried_from": str(source.stable_id), **reason}
    if source.schedule_id is not None:
        why["schedule_id"] = str(source.schedule_id)
    return why


def carry(
    session: Session,
    *,
    source: Transaction,
    survivor: Transaction,
    token_id: uuid.UUID | None,
    reason: dict[str, str],
) -> None:
    """``survivor`` (the row that superseded ``source``) takes the tags of
    ``source`` it does not have, but for those somebody took off it, and what
    was taken off ``source``. ``reason`` names what carried them
    (``match_id``, ``transfer_id``, ``pending_id``, ``cash_id``); a carried
    tag carried on keeps the earlier ones, so each undo finds it."""
    if source.stable_id == survivor.stable_id:
        return
    off, to = TransactionTagOff, literal(survivor.stable_id, PG_UUID(as_uuid=True))
    session.execute(
        pg_insert(off)
        .from_select(
            ["stable_id", "tag_id", "from_line", "carried"],
            select(
                to,
                off.tag_id,
                off.from_line,
                off.carried.op("||", return_type=_UUIDS)(_carried_by(reason)),
            ).where(
                off.stable_id == source.stable_id,
                off.tag_id.not_in(
                    select(TransactionTag.tag_id).where(
                        TransactionTag.stable_id == survivor.stable_id
                    )
                ),
            ),
        )
        .on_conflict_do_nothing()
    )
    with _Changes(session, [survivor.id], token_id, carried_from(source, reason)):
        session.execute(
            pg_insert(TransactionTag)
            .from_select(
                ["stable_id", "tag_id", "carried"],
                select(
                    to,
                    TransactionTag.tag_id,
                    TransactionTag.carried.op("||", return_type=_UUIDS)(_carried_by(reason)),
                ).where(
                    TransactionTag.stable_id == source.stable_id,
                    TransactionTag.tag_id.not_in(
                        select(off.tag_id).where(off.stable_id == survivor.stable_id)
                    ),
                ),
            )
            .on_conflict_do_nothing()
        )


def give_back(
    session: Session, *, tx: Transaction, token_id: uuid.UUID | None, reason: dict[str, str]
) -> None:
    """Undo a ``carry``: take off ``tx`` the tags ``reason`` brought, and
    forget what it said was taken off. What a person or an agent did to
    ``tx``, before or since, stays."""
    with _Changes(session, [tx.id], token_id, {"given_back": True, **reason}):
        for table in (TransactionTag, TransactionTagOff):
            session.execute(
                delete(table)
                .where(
                    table.stable_id == tx.stable_id,
                    table.carried.op("@>", is_comparison=True)(_carried_by(reason)),
                )
                .execution_options(synchronize_session=False)
            )


# ---------------------------------------------------------------------------
# What a schedule and a rule add
# ---------------------------------------------------------------------------


def of_schedule(schedule_id: uuid.UUID) -> dict[str, str]:
    return {"source": "schedule", "schedule_id": str(schedule_id)}


def _put_planned(
    session: Session,
    rows: Collection[Transaction],
    tag_ids: Collection[uuid.UUID],
    by: uuid.UUID,
) -> None:
    """Put the tags ``by`` (a schedule, a match) brings on ``rows``, without
    those somebody took off."""
    off = _off(session, [row.stable_id for row in rows])
    new = [
        {"stable_id": row.stable_id, "tag_id": tag_id, "carried": [by]}
        for row in rows
        for tag_id in tag_ids
        if tag_id not in off.get(row.stable_id, ())
    ]
    if new:
        session.execute(pg_insert(TransactionTag).values(new).on_conflict_do_nothing())


def from_schedule(session: Session, tx: Transaction, schedule: Schedule) -> None:
    """A planned payment starts with the tags of its schedule, once: entering
    it is the same row, and a match carries them to the bank transaction."""
    if schedule.tags:
        with _Changes(session, [tx.id], None, of_schedule(schedule.id)):
            _put_planned(session, [tx], [tag.id for tag in schedule.tags], schedule.id)


def from_only_line(
    session: Session,
    tx: Transaction,
    tag_ids: Collection[uuid.UUID],
    *,
    by: uuid.UUID,
    why: dict[str, str],
    token_id: uuid.UUID | None,
) -> None:
    """A split came down to one category line, so ``tx`` has that category
    and no lines: it takes the line's tags (``not_off``) itself. ``by`` is
    what brought them: undoing that match takes them off."""
    if tag_ids:
        # Off the whole and on this line, which is the whole now.
        session.execute(
            delete(TransactionTagOff)
            .where(
                TransactionTagOff.stable_id == tx.stable_id, TransactionTagOff.tag_id.in_(tag_ids)
            )
            .execution_options(synchronize_session=False)
        )
        with _Changes(session, [tx.id], token_id, why):
            _put_planned(session, [tx], tag_ids, by)


def follow_schedule(
    session: Session, schedule: Schedule, rows: Sequence[Transaction], *, was: Collection[Tag]
) -> None:
    """After the schedule's tags changed from ``was``: its upcoming payments
    ``rows`` get the new ones and lose the ones it no longer has, unless
    somebody put them there. Nothing else about them changes, and a tag taken
    off one of them stays off."""
    old, now = {t.id for t in was}, {t.id for t in schedule.tags}
    if not rows or old == now:
        return
    with _Changes(session, [row.id for row in rows], None, of_schedule(schedule.id)):
        _put_planned(session, rows, now - old, schedule.id)
        if gone := old - now:
            session.execute(
                delete(TransactionTag)
                .where(
                    id_in(TransactionTag.stable_id, [row.stable_id for row in rows]),
                    TransactionTag.tag_id.in_(gone),
                    TransactionTag.carried.op("@>", is_comparison=True)(
                        _carried_by({"schedule_id": str(schedule.id)})
                    ),
                )
                .execution_options(synchronize_session=False)
            )


@dataclass(frozen=True)
class RuleMatches:
    """The transactions one rule matched."""

    rule_id: uuid.UUID
    stable_ids: Collection[uuid.UUID]


def _of_rules(
    session: Session, rule_ids: Collection[uuid.UUID], *, hold: bool
) -> tuple[dict[uuid.UUID, set[uuid.UUID]], dict[uuid.UUID, Tag]]:
    """The tags of these rules as they are now, and by id. ``hold`` keeps them
    until the caller commits: a tag merged or deleted while this waited for it
    has changed its rules, so they are read again."""
    links = select(rule_tags.c.rule_id, rule_tags.c.tag_id).where(
        id_in(rule_tags.c.rule_id, rule_ids)
    )
    while True:
        of: dict[uuid.UUID, set[uuid.UUID]] = {}
        for rule_id, tag_id in session.execute(links):
            of.setdefault(rule_id, set()).add(tag_id)
        tags = {tag.id: tag for tag in by_ids(session, set().union(*of.values()), hold=hold)}
        if all(wanted <= tags.keys() for wanted in of.values()):
            return of, tags


def from_rules(
    session: Session,
    given: Sequence[RuleMatches],
    *,
    token_id: uuid.UUID | None,
    dry_run: bool = False,
) -> int:
    """Put each rule's tags on the transactions it matched: all but those
    they have and those somebody took off them (``_off``). Two rules with one tag: the
    first added it. Returns how many transactions changed, or would."""
    from purser import audit

    wanted = sorted({stable_id for rule in given for stable_id in rule.stable_ids}, key=str)
    if not wanted:
        return 0
    live = {
        stable_id: row_id
        for row_id, stable_id in session.execute(
            select(Transaction.id, Transaction.stable_id).where(
                id_in(Transaction.stable_id, wanted), _live()
            )
        )
    }
    of, tags = _of_rules(session, {rule.rule_id for rule in given}, hold=not dry_run)
    has: dict[uuid.UUID, set[uuid.UUID]] = {stable_id: set() for stable_id in live}
    for stable_id, tag_id in session.execute(
        select(TransactionTag.stable_id, TransactionTag.tag_id).where(
            id_in(TransactionTag.stable_id, list(live)), id_in(TransactionTag.tag_id, list(tags))
        )
    ):
        has[stable_id].add(tag_id)
    off = _off(session, list(live))
    changed: set[uuid.UUID] = set()
    steps: list[tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]] = []
    own: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for rule in given:
        wants = of.get(rule.rule_id, set())
        for stable_id in rule.stable_ids:
            if stable_id not in live:
                continue
            own.update((stable_id, tag_id) for tag_id in has[stable_id] & wants)
            if new := sorted(wants - has[stable_id] - off.get(stable_id, set())):
                has[stable_id].update(new)
                changed.add(stable_id)
                steps.append((rule.rule_id, stable_id, new))
    if dry_run:
        return len(changed)
    if own:
        # One a match brought is now the transaction's own: undoing the match
        # leaves what a rule says of it.
        rows, had = zip(*own, strict=True)
        pairs = select(
            func.unnest(literal(list(rows), _UUIDS)).label("stable_id"),
            func.unnest(literal(list(had), _UUIDS)).label("tag_id"),
        ).subquery()
        session.execute(
            sql_update(TransactionTag)
            .where(
                TransactionTag.stable_id == pairs.c.stable_id,
                TransactionTag.tag_id == pairs.c.tag_id,
                func.cardinality(TransactionTag.carried) > 0,
            )
            .values(carried=[])
            .execution_options(synchronize_session=False)
        )
    if not steps:
        return 0
    now = snapshots(session, [live[stable_id] for stable_id in changed])
    changes: list[tuple[uuid.UUID, dict[str, Any], dict[str, Any]]] = []
    for rule_id, stable_id, new in steps:
        before = now[live[stable_id]]
        said = [*before["tags"], *({"id": str(t), "name": tags[t].name} for t in new)]
        after = {**before, "tags": sorted(said, key=lambda t: (t["name"].casefold(), t["id"]))}
        now[live[stable_id]] = after
        changes.append(
            (live[stable_id], before, {**after, "source": "rule", "rule_id": str(rule_id)})
        )
    session.execute(
        pg_insert(TransactionTag)
        .from_select(
            ["stable_id", "tag_id"],
            select(
                func.unnest(literal([s for _, s, new in steps for _ in new], _UUIDS)),
                func.unnest(literal([t for _, _, new in steps for t in new], _UUIDS)),
            ),
        )
        .on_conflict_do_nothing()
    )
    audit.record_many(
        session,
        actor_token_id=token_id,
        action=ACTION,
        entity_type="transaction",
        changes=changes,
    )
    return len(changed)


def from_import(
    session: Session,
    rows: Mapping[uuid.UUID, Collection[uuid.UUID]],
    *,
    joined: Collection[uuid.UUID],
    token_id: uuid.UUID | None,
) -> None:
    """Put the tags a file names on the transactions its import just made:
    ``rows``, by id. A split made with tags on its lines is among them with
    none of its own. One of ``joined`` took in a row an earlier import
    brought, with that row's tags: what somebody took off it stays off."""
    from purser import audit

    if not rows:
        return
    stable = {
        row_id: stable_id
        for row_id, stable_id in session.execute(
            select(Transaction.id, Transaction.stable_id).where(id_in(Transaction.id, rows))
        )
    }
    before: dict[uuid.UUID, Snapshot] = {row_id: {"tags": []} for row_id in rows}
    before |= snapshots(session, joined)
    off = _off(session, [stable[row_id] for row_id in joined])
    new = [
        (stable[row_id], tag_id)
        for row_id, tag_ids in rows.items()
        for tag_id in tag_ids
        if tag_id not in off.get(stable[row_id], ())
    ]
    if new:
        session.execute(
            pg_insert(TransactionTag)
            .from_select(
                ["stable_id", "tag_id"],
                select(
                    func.unnest(literal([stable_id for stable_id, _ in new], _UUIDS)),
                    func.unnest(literal([tag_id for _, tag_id in new], _UUIDS)),
                ),
            )
            .on_conflict_do_nothing()
        )
    after = snapshots(session, rows)
    audit.record_many(
        session,
        actor_token_id=token_id,
        action=ACTION,
        entity_type="transaction",
        changes=[
            (row_id, before[row_id], {**now, "source": "import"})
            for row_id, now in after.items()
            if now != before[row_id]
        ],
    )


def forget(session: Session, stable_ids: Collection[uuid.UUID]) -> None:
    """After a guarded purge: the tags no surviving row carries, and what was
    taken off, go with the rows, as their memos do."""
    for table in (TransactionTag, TransactionTagOff) if stable_ids else ():
        session.execute(
            delete(table).where(
                id_in(table.stable_id, list(set(stable_ids))),
                ~select(Transaction.id).where(Transaction.stable_id == table.stable_id).exists(),
            )
        )
