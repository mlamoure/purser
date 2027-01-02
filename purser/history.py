"""A transaction's history: who or what created it, when, and every later
change (issue #981, DESIGN §4 "Transaction history", decision 181).

The history is one resource behind REST ``GET /transactions/{id}/history``
and the MCP tool ``get_transaction_history``; the web app renders exactly
what it returns and holds no visibility rules of its own.

What "this transaction" covers is its bank line's lineage
(``purser.lineage``): the correction chain back to the original (a posted
row is corrected by a reversal and a replacement, so an edit leaves a new
row) and the rows the line was carried on from (a pending row superseded by
its posted row). Whichever row of that lineage is asked about, the answer is
the same. A merge into a transfer, a split's backing rows and a match end a
lineage: a transfer made by merging bank rows has its own history (created
by Purser's transfer link or by whoever confirmed it), and a bank row that
settled a manual entry shows the settlement as a change, not the entry's own
history. Undoing a match carries the entry on as a fresh copy, so the copy's
lineage continues the entry's (``_reopened_as`` / ``_reopened_from``).

``created`` is resolved from the original row, never the head: a bank row
an API token recategorized was still created by the bank feed. It lives on
the row itself (``origin``, ``created_by``, ``created_at``,
``source_fetch_id``), so it never expires. ``changes`` come from
``audit_log`` change rows about any row of the lineage, its matches and its
reconciliation acceptance; they are pruned after ``audit_retention_days``.

Names follow existing access (owner decisions 2026-11-30): a person's name
(display name, else email) goes to every caller who may read the row, a
token's own name and revocation only to a caller who may manage that token
(``admin.service.may_manage_token``, decision 75). A browser sign-in's token
name (``session:<method>:<email>``) is never returned.
"""

import base64
import binascii
import contextlib
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import Text, and_, cast, or_, select, text
from sqlalchemy.orm import Session, selectinload

from purser import appsettings, audit, crypto, lineage, privacy, tags, transaction_identity
from purser import rules as rules_service
from purser.admin import grants
from purser.admin.service import may_manage_token
from purser.ledger.tx_read import get_transaction
from purser.models import (
    Account,
    AccountReconciliation,
    AccountStartingBalance,
    ApiToken,
    AssetValueChange,
    AuditLog,
    BrokerageTrueUp,
    Connection,
    Match,
    PlaidItem,
    PositionEvent,
    Posting,
    RawFetch,
    Schedule,
    Transaction,
    TransactionVoid,
    User,
)

DEFAULT_LIMIT = 20
# An agent's answer stays small: the newest few changes, more by cursor.
MCP_DEFAULT_LIMIT = 5
MAX_LIMIT = 50
# A transaction's change rows are a handful; this bounds a pathological one
# (thousands of automated edits of one row) without paging the plaintext scan.
_SCAN_CAP = 2000

HistorySource = Literal["person", "api_token", "bank_feed", "file_import", "purser"]
HistoryChannel = Literal["ui", "rest", "mcp"]
HistoryAction = Literal[
    "category_changed",
    "category_set",
    "edited",
    "split",
    "unsplit",
    "matched",
    "match_undone",
    "posted",
    "voided",
    "restored",
    "converted_to_transfer",
    "transfer_linked",
    "transfer_unlinked",
    "adjustment_accepted",
    "other",
]
CategorySource = Literal["rule", "ai", "deterministic", "hand_entry", "person", "schedule"]
PurserKind = Literal[
    "reconciliation_adjustment",
    "schedule_instance",
    "transfer_link",
    "match_settlement",
    "starting_balance",
    "balance_adjustment",
    "other",
]
FeedProvider = Literal["simplefin", "plaid"]


class HistoryUser(BaseModel):
    """A person: the owner of a token, or who signed in. Every caller who
    may read the row sees it (owner decision 2026-11-30)."""

    id: uuid.UUID
    name: str = Field(description="display name, else email")
    is_you: bool = Field(description="this person is the caller's own user")


class HistoryToken(BaseModel):
    """An API token, only when the caller may manage it (decision 75): the
    token itself, the same user's browser sign-in, or an admin-scoped caller."""

    id: uuid.UUID
    name: str
    revoked_at: datetime | None = Field(description="when it was revoked; null while it works")


class HistoryActor(BaseModel):
    kind: Literal["person", "api_token", "purser"]
    is_you: bool = Field(
        description="person: the caller's own user; api_token: the caller's own token"
    )
    user: HistoryUser | None = Field(
        description="the person, or the token's owner; null for Purser itself"
    )
    token: HistoryToken | None = Field(
        description="api_token only, and only when the caller may manage that token"
    )


class HistoryFeed(BaseModel):
    provider: FeedProvider
    connection: str | None = Field(description="the institution's name when the provider gave one")
    synced_at: datetime


class HistoryFile(BaseModel):
    format: str = Field(description="qif, quicken, csv, ...")
    imported_at: datetime


class HistoryPurser(BaseModel):
    kind: PurserKind
    label: str


class HistoryCreated(BaseModel):
    at: datetime
    source: HistorySource
    actor: HistoryActor | None = Field(
        description="person / api_token; the importing actor for file_import; who started it "
        "for purser, when known"
    )
    channel: HistoryChannel | None = Field(
        description="how it was created; null when the creating audit row is gone (retention)"
    )
    feed: HistoryFeed | None = Field(description="bank_feed only")
    file: HistoryFile | None = Field(description="file_import only")
    purser: HistoryPurser | None = Field(description="purser only: what made the row")
    bank_text: str | None = Field(
        default=None,
        description="the original row's description (decision 413): the bank's text for a "
        "bank_feed row, the file's text for a file_import, the text entered for a person's or a "
        "token's row; null when it had none or the call withholds descriptions",
    )


class HistoryChange(BaseModel):
    revision_id: uuid.UUID | None = Field(description="exact ledger revision after this change")
    reversal_revision_id: uuid.UUID | None = Field(
        description="the reversal half of a posted correction"
    )
    at: datetime
    action: HistoryAction
    label: str = Field(description="what happened, in plain words")
    detail: str | None = Field(
        description="what changed, in plain words; null or reduced when the call withholds "
        "payee, description or amount"
    )
    category_source: CategorySource | None = Field(
        description="where a category came from, when the change recorded it"
    )
    actor: HistoryActor
    channel: HistoryChannel | None = Field(
        description="ui, rest or mcp; null for Purser's own work or when unknown"
    )
    request_id: uuid.UUID | None = Field(
        description="the request that made it, for the Audit log; null for scheduled work"
    )


class TransactionHistory(BaseModel):
    """Who or what created a transaction, when, and every later change across
    its correction chain, newest first (#981)."""

    transaction_id: uuid.UUID
    original_revision_id: uuid.UUID | None = Field(description="exact first revision when known")
    created: HistoryCreated | None = Field(
        description="read from the lineage's first row; null when that row is not known: the "
        "transaction was corrected more times than one history follows back "
        "(may_be_incomplete is then true)"
    )
    changes: list[HistoryChange]
    next_cursor: str | None
    retention_days: int
    may_be_incomplete: bool = Field(
        description="changes may be missing: the chain's original is older than "
        "retention_days (pruned), it has more changes than one history reads, or it was "
        "corrected more times than one history follows"
    )
    can_open_audit_log: bool = Field(description="the caller may read the Audit log (admin)")


# The disclosure declaration shared by the REST route and the MCP tool: a
# change's detail can quote payees (scrubbed by value as a safety net),
# narrative and single amounts. The service renders detail withhold-aware and
# names what it left out (``privacy.note``); no key path carries them. People's
# and tokens' names are not payees: a person named like a payee keeps their
# name under ``withhold=payee``.
_NAMES = tuple(
    f"{at}actor.{who}.name" for at in ("created.", "changes[].") for who in ("user", "token")
)
HISTORY_EMITS = privacy.Emits(
    payee=True,
    narrative=True,
    rule_text=True,
    skip=_NAMES,
    description=("created.bank_text",),
)


class BadCursor(ValueError):
    """A cursor this endpoint did not hand out."""


def transaction_history(
    session: Session,
    *,
    tx_id: uuid.UUID,
    caller: ApiToken,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    withheld: Iterable[str] = (),
) -> TransactionHistory:
    """The history of ``tx_id`` for ``caller``: raises ``NotFoundError``
    exactly when ``ledger.get_transaction`` does (the 404 of
    ``GET /transactions/{id}``), ``BadCursor`` for a cursor it did not hand
    out. ``withheld`` is the call's ``withhold``: a change's detail leaves
    those values out, and what it left out is noted for the response's
    ``withheld`` and the audit call row (``privacy.note``)."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    after = _decode_cursor(cursor) if cursor else None
    asked = get_transaction(session, transaction_identity.resolve(session, tx_id))
    chain = _lineage(session, asked)
    ctx = _Context(session=session, caller=caller, withheld=set(withheld))
    if privacy.AMOUNT in ctx.withheld:
        ctx.amounts |= _lineage_amounts(session, chain.ids)
    root = chain.original
    if root is None and chain.cut:
        root = session.get(Transaction, transaction_identity.outward_id(asked))
    created = _created(ctx, chain, root) if root is not None else None
    entries, capped = _entries(ctx, chain)
    if after is not None:
        entries = [e for e in entries if e.key < after]
    page = entries[:limit]
    more = len(entries) > limit
    changes = _render(ctx, chain, page)
    retention = appsettings.effective().audit_retention_days
    privacy.note(observed=ctx.observed, left_out=ctx.left_out)
    return TransactionHistory(
        transaction_id=transaction_identity.outward_id(asked),
        original_revision_id=root.id if root else None,
        created=created,
        changes=changes,
        next_cursor=_encode_cursor(page[-1].key) if more and page else None,
        retention_days=retention,
        # Wall-clock time, as ``audit.prune_expired`` cuts by. A chain with
        # more change rows than the scan reads has lost its oldest too, and
        # one longer than the lineage walks follow has rows left unread.
        may_be_incomplete=capped
        or chain.cut
        or chain.original is None
        or chain.original.created_at < datetime.now(UTC) - timedelta(days=retention),
        can_open_audit_log=grants.acts_as_admin(session, caller),
    )


# --------------------------------------------------------------------------
# The lineage
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Chain:
    head: uuid.UUID
    # None when the walk back stopped before the first row (``cut``): the
    # row it stopped on is not the original, so it names no maker.
    original: Transaction | None
    ids: frozenset[uuid.UUID]
    # A walk used all its hops: rows of the lineage were left unread.
    cut: bool = False


def _is_reversal(session: Session, tx: Transaction) -> bool:
    """A correction chain alternates original <- reversal <- replacement <-
    reversal ... along ``reverses_id``: a row an odd number of hops from the
    chain's root is a reversal. One recursive query, bounded."""
    if tx.reverses_id is None:
        return False
    depth = session.execute(
        text(
            "WITH RECURSIVE up(id, reverses_id, depth) AS ("
            " SELECT id, reverses_id, 0 FROM transactions WHERE id = :id"
            " UNION ALL"
            " SELECT t.id, t.reverses_id, up.depth + 1 FROM transactions t"
            " JOIN up ON t.id = up.reverses_id WHERE up.depth < 256"
            ") SELECT max(depth) FROM up"
        ),
        {"id": tx.id},
    ).scalar_one()
    return bool(depth % 2)


def _lineage(session: Session, asked: Transaction) -> _Chain:
    """The bank line ``asked`` belongs to, whichever of its rows it is: forward
    to the row that carries it now, then back through corrections and
    posted successions to its first sighting (``lineage.current_rows`` and
    ``lineage.ancestry``). A reversal stands for the row it corrected.

    Those walks stop after ``lineage``'s hop cap, which other callers rely
    on (#998), so a walk that stopped with a row still beyond it is noted
    (``cut``), and when that was the walk back, the row it stopped on is
    not presented as the original (#1003)."""
    start = asked.id
    if _is_reversal(session, asked) and asked.reverses_id is not None:
        start = asked.reverses_id
    head = lineage.current_rows(session, [start])[start]
    for _ in range(_MAX_REOPENS):
        reopened = _reopened_as(session, head)
        if reopened is None:
            forward_cut = lineage.has_later_row(session, head)
            break
        head = lineage.current_rows(session, [reopened])[reopened]
    else:
        forward_cut = True
    rows: list[uuid.UUID] = []
    at = head
    for _ in range(_MAX_REOPENS):
        earlier = lineage.ancestry(session, [at])[at]
        rows += earlier
        first = earlier[-1] if earlier else at
        previous = _reopened_from(session, first)
        if previous is None:
            back_cut = lineage.has_earlier_row(session, first)
            break
        rows.append(previous)
        at = previous
    else:
        back_cut = True
    original = None
    if not back_cut:
        original = session.get(Transaction, rows[-1] if rows else head)
        assert original is not None
    return _Chain(
        head=head,
        original=original,
        ids=frozenset({head, *rows, asked.id}),
        cut=forward_cut or back_cut,
    )


def _lineage_amounts(session: Session, ids: Iterable[uuid.UUID]) -> set[str]:
    """Every amount of the lineage's rows (each leg: a transfer's other side,
    a split's lines) and of the rows a match paired with them (the bill an
    entry settled): what text the history quotes must not repeat when the
    call withholds amounts, in any spelling (#1003)."""
    rows = set(ids)
    for expected_id, posted_id in session.execute(
        select(Match.expected_id, Match.posted_id).where(
            or_(Match.expected_id.in_(rows), Match.posted_id.in_(rows))
        )
    ).all():
        rows |= {expected_id, posted_id}
    return {
        str(amount)
        for amount in session.scalars(
            select(Posting.amount).where(Posting.transaction_id.in_(rows))
        )
    }


# Undoing a match re-opens the expected as a fresh copy (``matching.
# release_settlement``): the copy carries the entry on, so its history is the
# entry's. The link is the ``match.unmatch`` audit row's plain
# ``replacement_id`` (the copy) and its match's ``expected_id`` (the entry);
# like every change row it is pruned after ``audit_retention_days``. An entry
# is matched and undone a handful of times at most.
_MAX_REOPENS = 64


def _reopened_as(session: Session, expected_id: uuid.UUID) -> uuid.UUID | None:
    """The copy an undone match re-opened expected_id as, if any."""
    return session.scalar(
        select(Transaction.id).where(Transaction.reopened_from_id == expected_id).limit(1)
    )


def _reopened_from(session: Session, copy_id: uuid.UUID) -> uuid.UUID | None:
    """The exact expected revision carried into this copy."""
    return session.scalar(select(Transaction.reopened_from_id).where(Transaction.id == copy_id))


# --------------------------------------------------------------------------
# Actors
# --------------------------------------------------------------------------


@dataclass
class _Context:
    session: Session
    caller: ApiToken
    withheld: set[str]
    tokens: dict[uuid.UUID, ApiToken] = field(default_factory=dict)
    users: dict[uuid.UUID, User] = field(default_factory=dict)
    # What rendered text carries (observed) and left out (left_out): the
    # call's privacy record and its ``withheld`` list.
    observed: set[str] = field(default_factory=set)
    left_out: set[str] = field(default_factory=set)
    # Under ``withhold=amount``: the amounts quoted text must not repeat (the
    # lineage's and its changes'), and their scrub, built once per page.
    amounts: set[str] = field(default_factory=set)
    known: privacy.KnownAmounts | None = None

    def load_tokens(self, ids: Iterable[uuid.UUID | None]) -> None:
        wanted = {i for i in ids if i is not None} - self.tokens.keys()
        if not wanted:
            return
        for token in self.session.scalars(select(ApiToken).where(ApiToken.id.in_(wanted))):
            self.tokens[token.id] = token
        owners = {t.user_id for t in self.tokens.values()} - self.users.keys()
        if owners:
            for user in self.session.scalars(select(User).where(User.id.in_(owners))):
                self.users[user.id] = user

    def actor(self, token_id: uuid.UUID | None) -> HistoryActor:
        token = self.tokens.get(token_id) if token_id is not None else None
        if token is None:
            return HistoryActor(kind="purser", is_you=False, user=None, token=None)
        owner = self.users.get(token.user_id)
        user = (
            HistoryUser(
                id=owner.id,
                name=owner.display_name or owner.email,
                is_you=owner.id == self.caller.user_id,
            )
            if owner is not None
            else None
        )
        if token.kind == "session":
            # A browser sign-in is the person; its token name
            # (session:<method>:<email>) is never shown.
            return HistoryActor(
                kind="person",
                is_you=token.user_id == self.caller.user_id,
                user=user,
                token=None,
            )
        shown = None
        if may_manage_token(self.session, self.caller, token):
            shown = HistoryToken(id=token.id, name=token.name, revoked_at=_revoked_at(token))
        return HistoryActor(
            kind="api_token", is_you=token.id == self.caller.id, user=user, token=shown
        )

    def quoted(self, value: str) -> str:
        """A name a detail quotes (a category, an account, a payee): when the
        call withholds amounts, the lineage's amounts are withheld from it in
        every spelling, as ``GET /transactions/{id}`` scrubs its strings, and
        ``amount`` is named in the call's ``withheld`` when one was."""
        if self.known is None:
            return value
        scrubbed, hit = self.known.sub(value)
        if hit:
            self.left_out.add(privacy.AMOUNT)
        return scrubbed

    def free_text(self, value: str) -> str:
        """Text a person or an agent wrote (a description, a note): it can
        quote an amount ("refund of 42.17 pending", "rent 1200"), so when the
        call withholds amounts the lineage's amounts are withheld from it in
        every spelling (``quoted``, #1003), and so is every other
        amount-shaped number, named in the call's ``withheld`` when one was
        (#176 Q1)."""
        if privacy.AMOUNT not in self.withheld:
            return value
        value = self.quoted(value)
        scrubbed = privacy.scrub_amounts(value)
        if scrubbed != value:
            self.left_out.add(privacy.AMOUNT)
        return scrubbed

    def narrative(self, value: str, reduced: str) -> str:
        """Free text filed under descriptions (a description, a note):
        ``reduced`` when the call withholds descriptions, else the text with
        amounts withheld when the call withholds those (``free_text``)."""
        if privacy.DESCRIPTION in self.withheld:
            return self.text(privacy.DESCRIPTION, value, reduced)
        return self.text(privacy.DESCRIPTION, self.free_text(value), reduced)

    def text(self, field_name: str, value: str, reduced: str) -> str:
        """``value`` when the call returns ``field_name``, else ``reduced``;
        either way, noted for the call's privacy record."""
        if field_name in self.withheld:
            self.left_out.add(field_name)
            return reduced
        self.observed.add(field_name)
        return value


def _revoked_at(token: ApiToken) -> datetime | None:
    """Revoking sets ``expires_at`` to the moment (``admin.service``); a
    token past its expiry stopped working then too. Wall-clock time, as
    ``admin.service`` uses for both."""
    if token.expires_at is not None and token.expires_at <= datetime.now(UTC):
        return token.expires_at
    return None


_CALL_CHANNELS = {"rest": "rest", "mcp": "mcp", "resource": "mcp"}


def _channels(session: Session, request_ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    """``{request_id: rest | mcp}`` from each request's call row: a change row
    carries the request's id, the call row its channel."""
    wanted = {r for r in request_ids if r is not None}
    if not wanted:
        return {}
    out: dict[uuid.UUID, str] = {}
    for request_id, channel in session.execute(
        select(AuditLog.request_id, AuditLog.channel).where(
            AuditLog.request_id.in_(wanted),
            AuditLog.kind.in_([audit.KIND_READ, audit.KIND_WRITE]),
        )
    ).all():
        if request_id is not None and channel in _CALL_CHANNELS:
            out[request_id] = _CALL_CHANNELS[channel]
    return out


def _channel(
    token: ApiToken | None, request_id: uuid.UUID | None, calls: dict[uuid.UUID, str]
) -> HistoryChannel | None:
    if token is None:
        return None
    if token.kind == "session":
        return "ui"
    found = calls.get(request_id) if request_id is not None else None
    return "rest" if found == "rest" else "mcp" if found == "mcp" else None


# --------------------------------------------------------------------------
# Created
# --------------------------------------------------------------------------

_FEED_PROVIDERS = ("simplefin", "plaid")
# The imports' own audit rows by the source their file is archived under:
# the register imports write ``{fmt}.import`` (``qif_import``); a Quicken
# file's investment import archives under ``quicken`` too and writes
# ``quicken.investments_import`` (``quicken_investments.commit``).
_IMPORT_ACTIONS: dict[str, tuple[str, ...]] = {
    "qif": ("qif.import",),
    "csv": ("csv.import",),
    "quicken": ("quicken.import", "quicken.investments_import"),
}
_FILE_IMPORT_ACTIONS = tuple(a for actions in _IMPORT_ACTIONS.values() for a in actions)


def _created(ctx: _Context, chain: _Chain, original: Transaction) -> HistoryCreated:
    session = ctx.session
    create_row = session.execute(
        select(AuditLog.request_id, AuditLog.at)
        .where(
            AuditLog.entity_type == "transaction",
            AuditLog.entity_id == original.id,
            AuditLog.kind == audit.KIND_CHANGE,
            AuditLog.action == "transaction.create",
        )
        .order_by(*audit.oldest_first())
        .limit(1)
    ).first()
    ctx.load_tokens([original.created_by])
    creator = ctx.tokens.get(original.created_by) if original.created_by else None

    request_id = create_row.request_id if create_row is not None else None
    # Null when the creating audit row was pruned (retention).
    created_channel = (
        _channel(creator, request_id, _channels(session, [request_id]))
        if create_row is not None
        else None
    )
    base: dict[str, Any] = {
        "at": original.created_at,
        "feed": None,
        "file": None,
        "purser": None,
    }
    # The row no longer shows its description (decision 413): History reads
    # the head's, the bank's latest text. Rows Purser made (merged transfers,
    # occurrences, adjustments) have none to show.
    head = session.get(Transaction, chain.head)
    if head is not None:
        # A posted void's zero row stands for the row it took out of the books.
        voided = session.scalar(
            select(TransactionVoid.original_id).where(
                TransactionVoid.head_id == head.id, TransactionVoid.restored_at.is_(None)
            )
        )
        if voided is not None:
            head = session.get(Transaction, voided) or head
    text_of = (head if head is not None else original).description
    if text_of and original.origin in ("import", "human", "agent"):
        base["bank_text"] = ctx.narrative(text_of, "") or None
    else:
        base["bank_text"] = None
    if original.origin == "import":
        raw = session.get(RawFetch, original.source_fetch_id) if original.source_fetch_id else None
        if raw is not None and (raw.connection_id is not None or raw.source in _FEED_PROVIDERS):
            connection = session.get(Connection, raw.connection_id) if raw.connection_id else None
            provider = connection.provider if connection is not None else raw.source
            item = session.get(PlaidItem, raw.connection_id) if raw.connection_id else None
            return HistoryCreated(
                **{
                    **base,
                    "feed": HistoryFeed(
                        provider=provider if provider in _FEED_PROVIDERS else "simplefin",
                        connection=item.institution_name if item is not None else None,
                        synced_at=raw.fetched_at,
                    ),
                },
                source="bank_feed",
                actor=None,
                channel=None,
            )
        if raw is None:
            # A file import keeps ``source_fetch_id`` NULL (qif_import,
            # decision 53) and writes its rows, its archive row and its own
            # audit row in one database transaction: all three carry that
            # transaction's start as their time.
            raw = session.execute(
                select(RawFetch)
                .where(
                    RawFetch.connection_id.is_(None),
                    RawFetch.fetched_at == original.created_at,
                )
                .limit(1)
            ).scalar_one_or_none()
        importer = session.execute(
            select(AuditLog.actor_token_id, AuditLog.request_id)
            .where(
                AuditLog.kind == audit.KIND_CHANGE,
                AuditLog.at == original.created_at,
                AuditLog.action.in_(
                    _IMPORT_ACTIONS.get(raw.source, (f"{raw.source}.import",))
                    if raw is not None
                    else _FILE_IMPORT_ACTIONS
                ),
            )
            .limit(1)
        ).first()
        actor_id = importer.actor_token_id if importer is not None else None
        ctx.load_tokens([actor_id])
        token = ctx.tokens.get(actor_id) if actor_id is not None else None
        return HistoryCreated(
            **{
                **base,
                "file": HistoryFile(format=raw.source, imported_at=raw.fetched_at)
                if raw is not None
                else None,
            },
            source="file_import",
            actor=ctx.actor(actor_id) if token is not None else None,
            channel=_channel(
                token,
                importer.request_id if importer is not None else None,
                _channels(session, [importer.request_id if importer is not None else None]),
            ),
        )
    if original.origin in ("human", "agent"):
        # Origin is the creating token's kind (ledger._actor_origin).
        by_person = creator.kind == "session" if creator is not None else original.origin == "human"
        return HistoryCreated(
            **base,
            source="person" if by_person else "api_token",
            actor=ctx.actor(creator.id) if creator is not None else None,
            channel=created_channel,
        )
    return HistoryCreated(
        **{**base, "purser": _purser_kind(ctx, original, chain.ids)},
        source="purser",
        actor=ctx.actor(creator.id) if creator is not None else None,
        channel=created_channel,
    )


def _purser_kind(ctx: _Context, original: Transaction, ids: frozenset[uuid.UUID]) -> HistoryPurser:
    """What made a row Purser wrote (origin system or rule), from the tables
    that record each kind: durable, unlike the audit rows."""
    session = ctx.session
    probes: list[tuple[Any, PurserKind, str]] = [
        (
            select(AccountReconciliation.id).where(AccountReconciliation.adjustment_tx_id.in_(ids)),
            "reconciliation_adjustment",
            "Reconciliation adjustment",
        ),
        (
            select(AccountStartingBalance.account_id).where(
                AccountStartingBalance.transaction_id.in_(ids)
            ),
            "starting_balance",
            "Starting balance",
        ),
        (
            select(BrokerageTrueUp.transaction_id).where(BrokerageTrueUp.transaction_id.in_(ids)),
            "balance_adjustment",
            "Balance true-up",
        ),
        (
            select(AssetValueChange.transaction_id).where(AssetValueChange.transaction_id.in_(ids)),
            "balance_adjustment",
            "Change in value",
        ),
    ]
    for stmt, kind, label in probes:
        if session.execute(stmt.limit(1)).first() is not None:
            return HistoryPurser(kind=kind, label=label)
    if original.schedule_id is not None:
        return HistoryPurser(kind="schedule_instance", label="Expected from a schedule")
    if (
        session.execute(
            select(PositionEvent.id).where(PositionEvent.transaction_id.in_(ids)).limit(1)
        ).first()
        is not None
    ):
        return HistoryPurser(kind="other", label="Cash of a recorded trade")
    if (
        session.execute(
            select(Transaction.id).where(Transaction.superseded_by == original.id).limit(1)
        ).first()
        is not None
    ):
        if original.origin != "system":
            return HistoryPurser(
                kind="transfer_link", label="Transfer linked from two bank transactions"
            )
        # Purser linked the two bank rows (#1484): the rule that did it, while
        # the link's audit row is kept.
        linked = session.execute(
            select(AuditLog.id)
            .where(
                AuditLog.entity_type == "transaction",
                AuditLog.entity_id == original.id,
                AuditLog.kind == audit.KIND_CHANGE,
                AuditLog.action == "transfer.auto_link",
            )
            .limit(1)
        ).scalar_one_or_none()
        how = None
        if linked is not None:
            entry = session.get(AuditLog, linked)
            after = ((entry.before_after or {}) if entry is not None else {}).get("after") or {}
            ids_named = _rule_ids(after)
            look = _Lookups(
                accounts={},
                by_path={},
                rows={},
                matches={},
                calls={},
                quote=ctx.quoted,
                rules=rules_service.rule_names(session, ids_named) if ids_named else {},
            )
            how = _how(ctx, look, after, "rule", rule_type=None)
        label = "Linked as a transfer automatically"
        return HistoryPurser(kind="transfer_link", label=f"{label}, {how}" if how else label)
    return HistoryPurser(kind="other", label="Made by Purser")


# --------------------------------------------------------------------------
# Changes: which audit rows, in which order (plaintext columns only)
# --------------------------------------------------------------------------

# Rows that are bookkeeping, not a change to the transaction: the rows a
# correction writes (its reversal and replacement are created alongside the
# change row that describes it), the matcher's proposals and their
# withdrawal, and a settlement following the bank line to its posted row.
_BOOKKEEPING = frozenset({"transaction.create", "match.propose", "match.rescind", "match.carry"})
# Actions that only restate how a merged transfer came to exist, on the
# merged row in the request that created it: ``created`` already says so.
_CREATION_ACTIONS = frozenset({"transfer.confirm", "transfer.auto_link"})
_RECONCILE_ACCEPT = "reconciliation.adjustment_accepted"

_Key = tuple[int, datetime, str]


@dataclass(frozen=True)
class _Entry:
    id: uuid.UUID
    at: datetime
    seq: int | None
    action: str
    entity_id: uuid.UUID | None
    request_id: uuid.UUID | None
    actor_token_id: uuid.UUID | None

    @property
    def key(self) -> _Key:
        """Newest first is descending by this key, as ``audit.latest_first``
        orders: ``seq`` (rows from before it existed sort older), then ``at``,
        then id."""
        return (self.seq if self.seq is not None else -1, self.at, str(self.id))


def _encode_cursor(key: _Key) -> str:
    seq, at, row_id = key
    return base64.urlsafe_b64encode(f"{at.isoformat()}|{seq}|{row_id}".encode()).decode()


def _decode_cursor(cursor: str) -> _Key:
    try:
        at_text, seq_text, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        at = datetime.fromisoformat(at_text)
        uuid.UUID(row_id)
        if at.tzinfo is None:
            raise ValueError("naive")
        return (int(seq_text), at, row_id)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise BadCursor("invalid cursor: pass the next_cursor a previous page returned") from None


def _entries(ctx: _Context, chain: _Chain) -> tuple[list[_Entry], bool]:
    """The chain's change rows, newest first, with bookkeeping dropped and the
    rows one action wrote twice folded into one (a void writes its record
    and its status change or correction; an answer of ``[account]`` writes a
    categorization and the conversion it made). Reads plaintext columns
    only; bounded by ``_SCAN_CAP``, and says whether the bound cut the
    oldest rows off."""
    session, ids = ctx.session, chain.ids
    match_ids = list(
        session.scalars(
            select(Match.id).where(or_(Match.expected_id.in_(ids), Match.posted_id.in_(ids)))
        )
    )
    accounts = list(
        session.scalars(
            select(AccountReconciliation.account_id).where(
                AccountReconciliation.adjustment_tx_id.in_(ids)
            )
        )
    )
    about = [
        and_(AuditLog.entity_type == "transaction", AuditLog.entity_id.in_(ids)),
        AuditLog.replacement_id.in_(ids),
    ]
    if match_ids:
        about.append(and_(AuditLog.entity_type == "match", AuditLog.entity_id.in_(match_ids)))
    if accounts:
        about.append(
            and_(
                AuditLog.entity_type == "account",
                AuditLog.entity_id.in_(accounts),
                AuditLog.action == _RECONCILE_ACCEPT,
            )
        )
    rows = session.execute(
        select(
            AuditLog.id,
            AuditLog.at,
            AuditLog.seq,
            AuditLog.action,
            AuditLog.entity_id,
            AuditLog.request_id,
            AuditLog.actor_token_id,
        )
        .where(AuditLog.kind == audit.KIND_CHANGE, or_(*about))
        .order_by(*audit.latest_first(), AuditLog.id.desc())
        .limit(_SCAN_CAP + 1)
    ).all()
    capped = len(rows) > _SCAN_CAP
    rows = rows[:_SCAN_CAP]
    entries = [_Entry(*row) for row in rows if row.action not in _BOOKKEEPING]
    accepts = [e.id for e in entries if e.action == _RECONCILE_ACCEPT]
    if accepts:
        # Acceptance is audited on the account: keep the ones about this row.
        wanted = {str(i) for i in ids}
        keep = {
            row.id
            for row in session.scalars(select(AuditLog).where(AuditLog.id.in_(accepts)))
            if {
                str(((row.before_after or {}).get("after") or {}).get(k))
                for k in ("adjustment_tx_id", "transaction_id")
            }
            & wanted
        }
        entries = [e for e in entries if e.action != _RECONCILE_ACCEPT or e.id in keep]
    original_id = chain.original.id if chain.original is not None else None
    creation = _creation_group(session, original_id) if original_id is not None else None
    groups: dict[Any, set[str]] = {}
    for e in entries:
        groups.setdefault(_group(e), set()).add(e.action)
    out = []
    for e in entries:
        actions = groups[_group(e)]
        if e.action == "transaction.void" and actions & {
            "transaction.void_recorded",
            "transaction.void_reapplied",
        }:
            continue
        if e.action == "transfer.convert" and "transaction.categorize" in actions:
            continue
        if (
            e.action in _CREATION_ACTIONS
            and e.entity_id == original_id
            and creation is not None
            and _group(e) == creation
        ):
            continue
        out.append(e)
    return out, capped


def _group(e: _Entry) -> Any:
    """Rows one action wrote: the same request, or for work no request
    carries (scheduled passes), the same transaction and actor."""
    return e.request_id if e.request_id is not None else (e.at, e.actor_token_id)


def _creation_group(session: Session, original_id: uuid.UUID) -> Any:
    row = session.execute(
        select(AuditLog.request_id, AuditLog.at, AuditLog.actor_token_id)
        .where(
            AuditLog.entity_type == "transaction",
            AuditLog.entity_id == original_id,
            AuditLog.action == "transaction.create",
        )
        .limit(1)
    ).first()
    if row is None:
        return None
    return row.request_id if row.request_id is not None else (row.at, row.actor_token_id)


# --------------------------------------------------------------------------
# Changes: what each one says (one batch of reads per page)
# --------------------------------------------------------------------------

_UNCATEGORIZED = frozenset({"expenses.uncategorized", "income.uncategorized"})
_CATEGORY_SOURCES = frozenset({"rule", "ai", "deterministic", "hand_entry", "person", "schedule"})
# Actions with a fixed meaning: (action, label). The ones that need the
# payload (a categorization, an edit, a status change, a match) are decided
# in ``_describe``; anything else is ``other`` with a readable label.
_FIXED: dict[str, tuple[HistoryAction, str]] = {
    "transaction.posted": ("posted", "Posted"),
    "transaction.void_posted": ("posted", "Posted by the bank"),
    "transaction.void_reapplied": ("voided", "Void applied again after a re-import"),
    "transaction.restore": ("restored", "Restored"),
    "transaction.unsplit": ("unsplit", "Split removed"),
    "transaction.split_attach": ("other", "Bank transaction attached to a split line"),
    "transaction.split_detach": ("other", "Bank transaction detached from a split line"),
    # A merge (#1042): the split's account line settled by the account's
    # bank row, the row becoming the record, and both undone.
    "merge.split_entry": ("other", "Account line matched to a bank transaction"),
    "merge.split_entry_back": ("other", "Account line waiting again (match undone)"),
    "merge.record": ("other", "Matched to a split's account line"),
    "merge.record_back": ("other", "Match undone: category given back"),
    "transaction.relink": ("other", "Moved to another account"),
    "transaction.import_override": ("edited", "Changed by an import's override"),
    # The match that gave the payee was undone (#1596).
    "transaction.restore_payee": ("edited", "Payee given back"),
    # Remind me tomorrow on a late row (#1188): the alert only.
    "transaction.remind": ("other", "Reminder set for the next day"),
    # A person's or an agent's cleared mark (#1455): the clearing mark only.
    "transaction.mark_cleared": ("other", "Marked cleared"),
    "transaction.unmark_cleared": ("other", "Cleared mark removed"),
    "transfer.confirm": ("transfer_linked", "Linked as a transfer"),
    "transfer.absorb": ("transfer_linked", "Took in the other account's bank transaction"),
    "transfer.unlink": ("transfer_unlinked", "Transfer unlinked"),
    "match.unmatch": ("match_undone", "Match undone"),
    "match.reject": ("other", "Proposed match rejected"),
    _RECONCILE_ACCEPT: ("adjustment_accepted", "Adjustment accepted"),
    "schedule.instance_reset": ("edited", "Reset to the schedule's estimate"),
    "schedule.resync": ("edited", "Updated from its schedule"),
    "schedule.refresh": ("edited", "Updated from its schedule"),
    "schedule.certainty_update": ("other", "Certainty updated"),
    "schedule.slot_certainty_update": ("other", "Certainty updated"),
    "schedule.statement_balance": ("other", "Statement balance recorded"),
    "account.starting_balance_replace": ("edited", "Starting balance updated"),
    "asset.value_change_reverse": ("voided", "Change in value reversed"),
}


@dataclass
class _Shape:
    """One side of an edit: a row as it stood, from the row itself (payee
    included) or from an audit payload (no payee)."""

    date: str | None
    description: str | None
    postings: list[tuple[uuid.UUID, str]]
    payee: str | None = None
    payee_id: uuid.UUID | None = None
    has_payee: bool = False


def _row_shape(tx: Transaction) -> _Shape:
    return _Shape(
        date=tx.date.isoformat(),
        description=tx.description,
        postings=[(p.account_id, str(p.amount)) for p in tx.postings],
        payee=tx.payee.name if tx.payee is not None else None,
        payee_id=tx.payee_id,
        has_payee=True,
    )


def _payload_shape(raw: Any) -> _Shape | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("postings"), list):
        return None
    postings = []
    for p in raw["postings"]:
        try:
            postings.append((uuid.UUID(str(p["account_id"])), str(p["amount"])))
        except (KeyError, ValueError, TypeError):
            return None
    return _Shape(date=raw.get("date"), description=raw.get("description"), postings=postings)


def _amount_text(value: str) -> str:
    try:
        return str(Decimal(value).quantize(Decimal("0.01")))
    except InvalidOperation:
        return value


@dataclass
class _Lookups:
    accounts: dict[uuid.UUID, Account]
    by_path: dict[str, Account]
    rows: dict[uuid.UUID, Transaction]
    matches: dict[uuid.UUID, Match]
    calls: dict[uuid.UUID, str]
    # ``_Context.quoted``: a name loses the amounts a call withholds.
    quote: Callable[[str], str]
    # The rules the page's changes name: {id: (type, short name)} (#1484).
    rules: dict[uuid.UUID, tuple[str, str]] = field(default_factory=dict)
    # The schedules its tag changes name: {id: label} (#1728).
    schedules: dict[uuid.UUID, str] = field(default_factory=dict)

    def name(self, account_id: uuid.UUID) -> str:
        account = self.accounts.get(account_id)
        return self.quote(account.name) if account is not None else "a removed account"

    def path_name(self, path: str) -> str:
        bare = path[1:-1] if path.startswith("[") and path.endswith("]") else path
        account = self.by_path.get(bare)
        return self.quote(account.name if account is not None else bare)

    def legs(self, shape: _Shape) -> tuple[list[tuple[uuid.UUID, str]], list[uuid.UUID]]:
        """(real legs with amounts, category accounts) of a shape."""
        real = [
            (a, amt)
            for a, amt in shape.postings
            if a in self.accounts and not self.accounts[a].is_virtual
        ]
        categories = [
            a for a, _ in shape.postings if a in self.accounts and self.accounts[a].is_virtual
        ]
        return real, categories


def _render(ctx: _Context, chain: _Chain, page: list[_Entry]) -> list[HistoryChange]:
    if not page:
        return []
    session = ctx.session
    full = {
        row.id: row
        for row in session.scalars(select(AuditLog).where(AuditLog.id.in_([e.id for e in page])))
    }
    payloads = {i: (row.before_after or {}) for i, row in full.items()}
    tx_ids: set[uuid.UUID] = set()
    match_ids: set[uuid.UUID] = set()
    voided_ids: dict[uuid.UUID, uuid.UUID] = {}
    paths: set[str] = set()
    for e in page:
        row = full[e.id]
        if row.entity_type == "match" and row.entity_id is not None:
            match_ids.add(row.entity_id)
        elif row.entity_id is not None:
            tx_ids.add(row.entity_id)
        if row.replacement_id is not None:
            tx_ids.add(row.replacement_id)
        if row.action in {"transaction.void_recorded", "transaction.void_reapplied"}:
            voided = (payloads[e.id].get("after") or {}).get("voided_id")
            if isinstance(voided, str):
                with contextlib.suppress(ValueError):
                    voided_ids[e.id] = uuid.UUID(voided)
                    tx_ids.add(voided_ids[e.id])
        for side in ("before", "after"):
            value = (payloads[e.id].get(side) or {}).get("category")
            if isinstance(value, str):
                paths.add(value[1:-1] if value.startswith("[") else value)
    matches = (
        {m.id: m for m in session.scalars(select(Match).where(Match.id.in_(match_ids)))}
        if match_ids
        else {}
    )
    tx_ids |= {m.expected_id for m in matches.values()}
    rows = (
        {
            t.id: t
            for t in session.scalars(
                select(Transaction)
                .options(selectinload(Transaction.postings), selectinload(Transaction.payee))
                .where(Transaction.id.in_(tx_ids))
            )
        }
        if tx_ids
        else {}
    )
    account_ids: set[uuid.UUID] = {p.account_id for t in rows.values() for p in t.postings}
    for payload in payloads.values():
        for side in ("before", "after"):
            shape = _payload_shape(payload.get(side))
            if shape is not None:
                account_ids |= {a for a, _ in shape.postings}
    accounts = (
        {a.id: a for a in session.scalars(select(Account).where(Account.id.in_(account_ids)))}
        if account_ids
        else {}
    )
    by_path = (
        {
            a.path: a
            for a in session.scalars(select(Account).where(cast(Account.path, Text).in_(paths)))
        }
        if paths
        else {}
    )
    ctx.load_tokens(e.actor_token_id for e in page)
    if privacy.AMOUNT in ctx.withheld:
        # The page's edits can name amounts no row holds any more (an
        # expected row edited in place keeps only its latest).
        for payload in payloads.values():
            for side in ("before", "after"):
                shape = _payload_shape(payload.get(side))
                if shape is not None:
                    ctx.amounts |= {amount for _, amount in shape.postings}
        ctx.known = privacy.KnownAmounts(ctx.amounts)
    rule_ids = {r for payload in payloads.values() for r in _rule_ids(payload.get("after"))}
    look = _Lookups(
        accounts=accounts,
        by_path=by_path,
        rows=rows,
        matches=matches,
        calls=_channels(session, (e.request_id for e in page)),
        quote=ctx.quoted,
        rules=rules_service.rule_names(session, rule_ids) if rule_ids else {},
        schedules=_schedule_labels(
            session, [payloads[e.id] for e in page if full[e.id].action == tags.ACTION]
        ),
    )
    out = []
    for e in page:
        row = full[e.id]
        action, label, detail, source = _describe(ctx, look, chain, row, payloads[e.id])
        token = ctx.tokens.get(e.actor_token_id) if e.actor_token_id is not None else None
        voided_revision = rows.get(voided_ids[e.id]) if e.id in voided_ids else None
        out.append(
            HistoryChange(
                revision_id=row.replacement_id
                or voided_ids.get(e.id)
                or (row.entity_id if row.entity_type == "transaction" else None),
                reversal_revision_id=(payloads[e.id].get("after") or {}).get("reversal_id")
                or (voided_revision.reverses_id if voided_revision else None),
                at=e.at,
                action=action,
                label=label,
                detail=detail,
                category_source=source,
                actor=ctx.actor(e.actor_token_id),
                channel=_channel(token, e.request_id, look.calls),
                request_id=e.request_id,
            )
        )
    return out


def _readable(action: str) -> str:
    """An action this module does not know, in words: ``transaction.foo_bar``
    reads "Foo bar"."""
    words = action.rsplit(".", 1)[-1].replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else "Changed"


def _describe(
    ctx: _Context,
    look: _Lookups,
    chain: _Chain,
    row: AuditLog,
    payload: dict[str, Any],
) -> tuple[HistoryAction, str, str | None, str | None]:
    """(action, label, detail, category_source) of one change row."""
    before = payload.get("before") or {}
    after = payload.get("after") or {}
    source = after.get("source") if after.get("source") in _CATEGORY_SOURCES else None
    action = row.action

    if action == "transaction.categorize":
        kind, label, detail, source = _categorized(ctx, look, row, before, after, source)
        how = _how(ctx, look, after, source, rule_type=rules_service.TYPE_CATEGORIZE)
        if how is not None and label in _SAYS_HOW:
            detail = f"{detail} {how}" if detail else how
        return kind, label, detail, source
    if action == "transaction.memo":
        return _memo_change(ctx, before, after)
    if action == "transaction.tags":
        label, detail = _tags_change(before, after)
        how = _tagged_how(ctx, look, after)
        return "edited", label, ", ".join(x for x in (detail, how) if x) or None, None
    if action in ("transaction.correct", "transaction.update", "transfer.convert"):
        old, new = _sides(look, row, before, after)
        if old is None or new is None:
            return "edited", "Edited", None, None
        kind, label, detail, category_source = _edit(
            ctx, look, old, new, converting=action == "transfer.convert"
        )
        if note := after.get("change_note"):
            shown = ctx.narrative(str(note), "Payment note withheld")
            detail = f"{detail}. {shown}" if detail else shown
        return kind, label, detail, category_source
    if action == "transaction.rename":
        # "Payee renamed from <bank text> to Whole Foods, by the rule “…”"
        # (#1484); rows renamed before the bank text was recorded say "to".
        name, bank = after.get("payee"), after.get("renamed_from")
        parts = []
        if name:
            moved = f"to {ctx.quoted(str(name))}"
            if bank:
                moved = f"from {ctx.quoted(str(bank))} {moved}"
            parts.append(ctx.text(privacy.PAYEE, moved, ""))
        how = _how(ctx, look, after, "rule", rule_type=rules_service.TYPE_RENAME)
        if how is not None:
            parts.append(how)
        return "edited", "Payee renamed", ", ".join(p for p in parts if p) or None, None
    if action == "transaction.void":
        reason = after.get("reason")
        if reason == "pending_posted":
            return "posted", "Posted by the bank", None, None
        if reason == "pending_vanished":
            return "voided", "Dropped by the bank", None, None
        if reason == "account.close":
            return "voided", "Voided when its account closed", None, None
        if reason == "split_backing_posted":
            return "other", "Now backs a split line", None, None
        return "voided", "Voided", None, None
    if action == "transaction.void_recorded":
        note = after.get("note")
        detail = ctx.narrative(note, "note withheld") if isinstance(note, str) and note else None
        return "voided", "Voided", detail, None
    if action == "transaction.split":
        old, new = _sides(look, row, before, after)
        lines = len(new.postings) - 1 if new is not None else None
        detail = f"{lines} lines" if lines and lines > 1 else None
        source = after.get("source")
        if source in ("schedule", "hand_entry"):
            # The match's lines and the difference a line
            # took when the bank amount differed.
            took = after.get("difference_target")
            if took and after.get("difference"):
                name = look.path_name(str(took))
                added = ctx.text(
                    "amount",
                    f"{_amount_text(str(after['difference']))} added to {name}",
                    f"the difference added to {name}",
                )
                detail = f"{detail}; {added}" if detail else added
            label = (
                "Split by its schedule"
                if source == "schedule"
                else "Split from its manual transaction"
            )
            return "split", label, detail, str(source)
        return "split", "Split", detail, None
    if action == "transaction.unsplit":
        old, new = _sides(look, row, before, after)
        detail = None
        if new is not None:
            _, categories = look.legs(new)
            detail = f"Back to {look.name(categories[0])}" if len(categories) == 1 else None
        return "unsplit", "Split removed", detail, None
    if action == "match.confirm":
        label = "Matched automatically" if after.get("auto") else "Matched"
        match = look.matches.get(row.entity_id) if row.entity_id is not None else None
        detail = None
        if match is not None:
            if match.expected_id in chain.ids:
                detail = "Matched to a bank transaction"
            else:
                expected = look.rows.get(match.expected_id)
                if expected is not None and expected.schedule_id is not None:
                    detail = "Matched a scheduled bill"
                elif expected is not None and expected.origin in ("human", "agent"):
                    detail = "Matched a manual entry"
                else:
                    detail = "Matched an expected row"
        return "matched", label, detail, None
    if action == _RECONCILE_ACCEPT:
        note = after.get("note")
        detail = ctx.narrative(note, "note withheld") if isinstance(note, str) and note else None
        return "adjustment_accepted", "Adjustment accepted", detail, None
    if action.startswith("transaction.") and action.rsplit(".", 1)[-1] in ("pending", "expected"):
        return "edited", f"Marked {action.rsplit('.', 1)[-1]}", None, None
    if action == "transfer.auto_link":
        # "Linked as a transfer automatically, by the rule “…”" (#1484).
        how = _how(ctx, look, after, "rule", rule_type=None)
        detail = f"automatically, {how}" if how else "automatically"
        return "transfer_linked", "Linked as a transfer", detail, None
    if action in _FIXED:
        kind, label = _FIXED[action]
        return kind, label, None, source
    return "other", _readable(action), None, source


def _memo_change(
    ctx: _Context, before: dict[str, Any], after: dict[str, Any]
) -> tuple[HistoryAction, str, str | None, str | None]:
    """A memo set, changed or removed (decision 413): an annotation, no
    correction. A memo a match or a transfer link carried over from the
    other row, and one its undo gave back, say so."""
    old, new = before.get("memo"), after.get("memo")
    if after.get("source") == "schedule":
        label = "Memo from its schedule"
    elif after.get("given_back"):
        label = "Carried memo given back"
    elif after.get("carried_from"):
        label = "Memo carried over"
    elif old is None:
        label = "Memo added"
    elif new is None:
        label = "Memo removed"
    else:
        label = "Memo changed"
    shown = new if new is not None else old
    detail = ctx.narrative(str(shown), "memo withheld") if shown else None
    return "edited", label, detail, None


def _tags_change(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, str | None]:
    """(label, detail) of a change of a row's tags (decision 510): the names
    put on and taken off, a split line's said to be one's, and those that went
    from one line to another. Tags a match or a transfer link brought, and ones
    its undo took off again, say so, and so does a tag that was merged or
    deleted."""
    if merged := after.get("merged"):
        return "Tag merged", f"{merged[0]} into {merged[1]}"
    if deleted := after.get("deleted"):
        return "Tag deleted", str(deleted)

    def held(side: dict[str, Any]) -> Counter[tuple[bool, str]]:
        found = Counter((False, str(t["name"])) for t in side.get("tags", []))
        found.update((True, str(t["name"])) for x in side.get("lines", []) for t in x["tags"])
        return found

    def said(changed: Counter[tuple[bool, str]]) -> str:
        return ", ".join(
            f"{name} on a split line" if on_line else name for on_line, name in sorted(changed)
        )

    was, now = held(before), held(after)
    added, removed = now - was, was - now
    if after.get("carried_from"):
        return "Tags carried over", said(added)
    if after.get("given_back"):
        return "Carried tags given back", said(removed)
    moved = [str(name) for name in after.get("moved", [])]
    to = f"{', '.join(moved)} to {'another split line' if len(moved) == 1 else 'other split lines'}"
    does = {"added": said(added), "moved": to if moved else "", "removed": said(removed)}
    does = {what: names for what, names in does.items() if names}
    if len(does) == 1:
        ((what, names),) = does.items()
        many = len(added) + len(removed) + len(moved) > 1
        return f"Tag{'s' if many else ''} {what}", names
    detail = "; ".join(f"{what} {names}" for what, names in does.items())
    return "Tags changed", detail[:1].upper() + detail[1:]


def _schedule_labels(session: Session, payloads: Iterable[dict[str, Any]]) -> dict[uuid.UUID, str]:
    """The schedules these entries name, each as Bills & income lists it."""
    from purser import schedules

    ids = {uuid.UUID(s) for p in payloads if (s := (p.get("after") or {}).get("schedule_id"))}
    found = session.scalars(select(Schedule).where(Schedule.id.in_(ids))) if ids else ()
    return {schedule.id: schedules.listed_name(session, schedule) for schedule in found}


def _tagged_how(ctx: _Context, look: _Lookups, after: dict[str, Any]) -> str | None:
    """What put these tags on the row (or took them off), when nobody chose
    it here: a rule, a schedule, the planned payment it was matched to, the
    file they came in."""
    if after.get("source") == "import":
        return "from the imported file"
    if after.get("source") == "rule":
        return _how(ctx, look, after, "rule", rule_type=rules_service.TYPE_RENAME)
    if "schedule_id" not in after:
        return None
    word = "from" if after.get("carried_from") else "by"
    name = look.schedules.get(uuid.UUID(after["schedule_id"]))
    if name is None:
        return f"{word} its schedule"
    return ctx.text(
        privacy.PAYEE, f"{word} the schedule “{ctx.quoted(name)}”", f"{word} its schedule"
    )


# The labels of a categorization that say how the category was chosen.
_SAYS_HOW = frozenset({"Category set", "Category changed", "Converted to a transfer"})
# Why Purser chose a category on its own (the audit's ``basis``, recorded
# from #1484 on; an older row says "automatically" alone).
_AUTOMATIC_BASIS = {
    "payee_history": "from this payee's earlier rows",
    "loan_payment": "as a payment on a loan",
}


def _rule_ids(after: Any) -> list[uuid.UUID]:
    """The rules a change's payload names: ``rule_id``, an import's older
    ``rule_ids``, or a transfer link's ``signal`` (``rule:<id>``,
    ``categorize_rule:<id>``)."""
    if not isinstance(after, dict):
        return []
    raw: list[Any] = [after.get("rule_id"), *(after.get("rule_ids") or [])]
    signal = after.get("signal")
    if isinstance(signal, str) and ":" in signal:
        raw.append(signal.split(":", 1)[1])
    out = []
    for value in raw:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            out.append(uuid.UUID(str(value)))
    return out


def _how(
    ctx: _Context,
    look: _Lookups,
    after: dict[str, Any],
    source: str | None,
    *,
    rule_type: str | None,
) -> str | None:
    """How a category (or a payee, or a transfer link) was chosen, in words
    (#1484): "by the rule “Whole Foods → Groceries”", "automatically, from
    this payee's earlier rows", "by AI (82% sure)". None for a person's or an
    agent's choice: the change's actor says who."""
    if source == "rule":
        named = [look.rules[r] for r in _rule_ids(after) if r in look.rules]
        # An older import row lists every rule it applied: the one of this
        # change's kind names it (any kind for a transfer link: a transfer
        # rule or a categorize rule to an account).
        name = next((n for kind, n in named if rule_type in (None, kind)), None)
        if name is None:
            return "by a rule" if after.get("source") == "rule" else None
        return ctx.text(privacy.DESCRIPTION, f"by the rule “{ctx.quoted(name)}”", "by a rule")
    if source == "deterministic":
        reason = _AUTOMATIC_BASIS.get(str(after.get("basis")))
        return f"automatically, {reason}" if reason else "automatically"
    if source == "ai":
        confidence = after.get("confidence")
        if isinstance(confidence, int | float) and not isinstance(confidence, bool):
            sure = (Decimal(str(confidence)) * 100).quantize(Decimal(1))
            return f"by AI ({sure}% sure)"
        return "by AI"
    return None


def _sides(
    look: _Lookups, row: AuditLog, before: dict[str, Any], after: dict[str, Any]
) -> tuple[_Shape | None, _Shape | None]:
    """A change's before and after: the rows themselves for a correction
    (immutable, payee included), else the audit payload's shapes."""
    if row.replacement_id is not None and row.entity_id is not None:
        old_row, new_row = look.rows.get(row.entity_id), look.rows.get(row.replacement_id)
        if old_row is not None and new_row is not None:
            return _row_shape(old_row), _row_shape(new_row)
    return _payload_shape(before), _payload_shape(after)


def _category_of(look: _Lookups, shape: _Shape) -> str | None:
    real, categories = look.legs(shape)
    if len(categories) == 1:
        return look.name(categories[0])
    if not categories and len(real) == 2:
        return "Transfer"
    return None


def _edit(
    ctx: _Context, look: _Lookups, old: _Shape, new: _Shape, *, converting: bool
) -> tuple[HistoryAction, str, str | None, str | None]:
    old_real, old_categories = look.legs(old)
    new_real, new_categories = look.legs(new)
    if len(new_real) >= 2 and len(old_real) < 2:
        others = [look.name(a) for a, _ in new_real if a not in {b for b, _ in old_real}]
        return (
            "converted_to_transfer",
            "Converted to a transfer",
            f"With {others[0]}" if len(others) == 1 else None,
            None,
        )
    if converting and len(old_real) >= 2 and len(new_real) < 2:
        name = look.name(new_categories[0]) if len(new_categories) == 1 else None
        return "edited", "Converted back to a category", name, None
    parts: list[str] = []
    category_changed = False
    old_cat, new_cat = _category_of(look, old), _category_of(look, new)
    if set(old_categories) != set(new_categories) and old_cat != new_cat:
        category_changed = True
        parts.append(f"{old_cat or 'none'} → {new_cat or 'none'}")
    if old.has_payee and new.has_payee and old.payee_id != new.payee_id:
        if privacy.PAYEE in ctx.withheld:
            refs = [crypto.payee_ref(p) if p else "none" for p in (old.payee_id, new.payee_id)]
            ctx.left_out.add(privacy.PAYEE)
            parts.append(f"Payee: {refs[0]} → {refs[1]}")
        else:
            ctx.observed.add(privacy.PAYEE)
            names = [ctx.quoted(p) if p else "none" for p in (old.payee, new.payee)]
            parts.append(f"Payee: {names[0]} → {names[1]}")
    if len(old_real) == 1 and len(new_real) == 1 and old_real[0][1] != new_real[0][1]:
        a, b = _amount_text(old_real[0][1]), _amount_text(new_real[0][1])
        parts.append(ctx.text("amount", f"Amount: {a} → {b}", "Amount changed"))
    if old.date and new.date and old.date != new.date:
        parts.append(f"Date: {old.date} → {new.date}")
    if (old.description or None) != (new.description or None):
        parts.append(
            ctx.narrative(
                f"Bank text: {old.description or 'none'} → {new.description or 'none'}",
                "Bank text changed",
            )
        )
    if category_changed and len(parts) == 1:
        paths_old = [look.accounts[a].path for a in old_categories if a in look.accounts]
        if not paths_old or set(paths_old) <= _UNCATEGORIZED:
            return "category_set", "Category set", new_cat, None
        return "category_changed", "Category changed", parts[0], None
    return "edited", "Edited", "; ".join(parts) or None, None


def _categorized(
    ctx: _Context,
    look: _Lookups,
    row: AuditLog,
    before: dict[str, Any],
    after: dict[str, Any],
    source: str | None,
) -> tuple[HistoryAction, str, str | None, str | None]:
    new_path = after.get("category")
    if source == "schedule" or after.get("restored"):
        # Where it came from is the news (decision 189): the schedule the
        # settled occurrence belongs to, or the undone match giving back the
        # row's earlier category.
        label = (
            "Category from its schedule"
            if source == "schedule"
            else "Match undone: category given back"
        )
        name = look.path_name(new_path) if isinstance(new_path, str) else None
        return "category_set", label, name, source
    if after.get("pending_id") and isinstance(new_path, str) and not new_path.startswith("["):
        # The bank posted a pending row and this row took its category
        # (decision 219; a matched pending's person choice, #824 round 3).
        return (
            "category_set",
            "Category kept from the pending row",
            look.path_name(new_path),
            source,
        )
    if isinstance(new_path, str) and new_path.startswith("["):
        return (
            "converted_to_transfer",
            "Converted to a transfer",
            f"With {look.path_name(new_path)}",
            source,
        )
    if row.replacement_id is not None:
        old, new = _sides(look, row, before, after)
        if old is not None and new is not None:
            kind, label, detail, _ = _edit(ctx, look, old, new, converting=False)
            if kind == "edited" and detail is None and isinstance(new_path, str):
                # The row already carried this category: the choice is
                # recorded as this source's (decision 177).
                return "category_set", "Category set", look.path_name(new_path), source
            return kind, label, detail, source
    old_path = before.get("category")
    if not isinstance(new_path, str):
        return "category_set", "Category set", None, source
    new_name = look.path_name(new_path)
    if after.get("provenance_only") or old_path == new_path:
        return "category_set", "Category set", new_name, source
    if not isinstance(old_path, str) or old_path in _UNCATEGORIZED:
        return "category_set", "Category set", new_name, source
    return (
        "category_changed",
        "Category changed",
        f"{look.path_name(old_path)} → {new_name}",
        source,
    )
