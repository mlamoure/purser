"""The shared queue, request threads and claim lifecycle."""

import json
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import JsonValue
from sqlalchemy import Select, and_, case, func, or_, select, true, tuple_
from sqlalchemy.orm import Session, aliased, load_only

from purser import audit, crypto, events, privacy, transaction_identity
from purser.agent_ui import kinds, prompts, settings
from purser.agent_ui.errors import RequestError
from purser.agent_ui.notify import notify
from purser.agent_ui.schemas import (
    ActivityIn,
    AgentActivityOut,
    AnswerIn,
    AnswerOut,
    Change,
    CompactItem,
    CreateIn,
    HoldingPin,
    PanelItem,
    Ref,
    ReleaseIn,
    ReplyIn,
    ReportedChange,
    RequestOut,
    RequestPreview,
    RequestStatus,
    ResolvedRef,
    StatusOut,
    Summary,
)
from purser.core import search_query
from purser.db import get_sessionmaker
from purser.event_subscriptions import key_matches_database
from purser.models import AgentRequest, AgentRequestClaim, AgentRequestEntry, ApiToken, User

LEASE = timedelta(minutes=15)
_PERSON = ("question", "reply")
_REQUEST = "agent_request"
_ANSWER_MARKDOWN = MarkdownIt("commonmark", {"html": False})


def _instant(session: Session) -> datetime:
    # Unlike now(), this is current after waiting for a row lock.
    return cast(datetime, session.scalar(select(func.clock_timestamp())))


def plaintext(session: Session, ciphertext: bytes | None) -> str | None:
    if ciphertext is None:
        return None
    try:
        return crypto.decrypt(ciphertext)
    except InvalidToken:
        if not key_matches_database(session):
            raise RequestError(503, "The encryption key cannot read this database") from None
        return None


def _item(
    row: AgentRequest,
    latest_kind: str,
    preview: str | None,
) -> RequestPreview:
    return RequestPreview.model_validate(
        {
            "id": row.id,
            "mode": row.mode,
            "status": row.status,
            "kinds": list(dict.fromkeys(anchor["kind"] for anchor in row.anchors)),
            "created_at": row.created_at,
            "queued_at": row.queued_at,
            "text_preview": preview[:120] if preview is not None else None,
            "follow_up": latest_kind == "reply",
        }
    )


def _known_amounts(
    anchors: list[dict[str, Any]], withheld: set[str]
) -> privacy.KnownAmounts | None:
    if privacy.AMOUNT not in withheld:
        return None
    amounts = [anchor["_facts"].get("amount") for anchor in anchors]
    return privacy.KnownAmounts(amount for amount in amounts if amount is not None)


def _text(
    value: str | None,
    withheld: set[str],
    known: privacy.KnownAmounts | None,
) -> str | None:
    if value is None:
        return None
    if privacy.DESCRIPTION in withheld:
        privacy.note(left_out={privacy.DESCRIPTION})
        return privacy.WITHHELD_TEXT
    if known is not None:
        value, removed = known.sub(value)
        scrubbed = privacy.scrub_amounts(value)
        if removed or scrubbed != value:
            privacy.note(left_out={privacy.AMOUNT})
        value = scrubbed
    return value


def _markdown_text(tokens: Sequence[Token]) -> Iterator[str]:
    for token in tokens:
        if token.children:
            yield from _markdown_text(token.children)
        elif token.type in {"text", "code_inline"}:
            yield token.content
        elif token.type in {"code_block", "fence"}:
            yield token.content
            yield " "
        elif token.type in {"softbreak", "hardbreak", "paragraph_close", "heading_close", "hr"}:
            yield " "


_AMOUNT_FILTER_KEYS = {"amount", "min_amount", "max_amount"}
_ANCHOR_LABEL_TEXT = (
    "name",
    "description",
    "memo",
    "payee",
    "account",
    "account_name",
    "category",
    "budget",
    "scope",
    "shown",
    "breakdown",
)


def _without_filter_amounts(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        search = search_query.redact_amount_terms(value, privacy.WITHHELD_TEXT)
        return privacy.scrub_amounts(search)
    if isinstance(value, list):
        return [_without_filter_amounts(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _without_filter_amounts(item)
            for key, item in value.items()
            if key.casefold() not in _AMOUNT_FILTER_KEYS
        }
    return value


def _safe_filters(context: dict[str, Any], withheld: set[str]) -> dict[str, Any]:
    filters = context.get("filters")
    if filters is None:
        return context
    if privacy.DESCRIPTION in withheld:
        privacy.note(left_out={privacy.DESCRIPTION})
        return {key: value for key, value in context.items() if key != "filters"}
    if privacy.AMOUNT in withheld:
        safe = _without_filter_amounts(filters)
        if safe != filters:
            privacy.note(left_out={privacy.AMOUNT})
            return {**context, "filters": safe}
    return context


_LOT_AMOUNTS = (
    "value",
    "versus_points",
    "cost_basis",
    "unrealized_gain",
    "total_return",
    "benchmark_return",
)
# A sale's and a Not sold yet holding row's figures are single amounts, as
# the tax reads declare them (#1346); the tiles and totals are aggregates.
_TAX_ROW_AMOUNTS = (
    "value",
    "proceeds",
    "cost_basis",
    "gain",
    "wash_sale_adjustment",
    "lots_value",
    "short_term_gain",
    "long_term_gain",
)


def _safe_anchors(anchors: list[dict[str, Any]], withheld: set[str]) -> list[dict[str, Any]]:
    if not withheld:
        return anchors
    result = []
    for original in anchors:
        facts = original["_facts"].copy()
        anchor = {key: value for key, value in original.items() if key not in ("label", "_facts")}
        if privacy.AMOUNT in withheld:
            amount = facts.pop("amount", None)
            known = privacy.KnownAmounts([amount]) if amount is not None else None
            if amount is not None:
                privacy.note(left_out={privacy.AMOUNT})
            # Scrub the narrative parts before composing the label, so
            # permitted aggregate figures in the label stay exact.
            for field in _ANCHOR_LABEL_TEXT:
                # These names are built from a share quantity and a ticker.
                if field == "name" and anchor["kind"] in ("sale", "sell_estimate"):
                    continue
                text = facts.get(field)
                if isinstance(text, str):
                    facts[field] = kinds.scrub_label_amounts(text, known)
        # A lot's figures are its own amounts, withheld as the lots read
        # withholds them; every other investment figure is an aggregate, and
        # the shares in no lot (a lot anchor with no lot_id) are valued
        # unwithheld, as the lots read's `unallocated_value` is.
        if privacy.AMOUNT in withheld and "lot_id" in anchor:
            for key in _LOT_AMOUNTS:
                if facts.pop(key, None) is not None:
                    privacy.note(left_out={privacy.AMOUNT})
        tax_row = anchor["kind"] == "sale" or anchor.get("part") == "unsold_holding"
        if privacy.AMOUNT in withheld and tax_row:
            for key in _TAX_ROW_AMOUNTS:
                if facts.pop(key, None) is not None:
                    privacy.note(left_out={privacy.AMOUNT})
        # A sell estimate's lot pieces are single amounts and their plans
        # descriptions, as the estimate read withholds them (#1347); its
        # totals are aggregates.
        if anchor["kind"] == "sell_estimate":
            pieces = [dict(piece) for piece in facts.get("lots") or []]
            for piece in pieces:
                if privacy.AMOUNT in withheld:
                    for key in ("cost_basis", "proceeds", "gain"):
                        if piece.pop(key, None) is not None:
                            privacy.note(left_out={privacy.AMOUNT})
                if privacy.DESCRIPTION in withheld and piece.pop("plan", None) is not None:
                    privacy.note(left_out={privacy.DESCRIPTION})
            if pieces:
                facts["lots"] = pieces
            outside = facts.get("unallocated")
            if privacy.AMOUNT in withheld and outside and outside.get("proceeds") is not None:
                facts["unallocated"] = {"shares": outside["shares"]}
                privacy.note(left_out={privacy.AMOUNT})
        # A lot's label is a description, as the lots read withholds it.
        lot_label = anchor["kind"] == "lot" and privacy.DESCRIPTION in withheld
        if lot_label and facts.pop("plan", None) is not None:
            privacy.note(left_out={privacy.DESCRIPTION})
        if privacy.PAYEE in withheld and facts.pop("payee", None):
            facts["name"] = "Transaction"
            privacy.note(left_out={privacy.PAYEE})
        if privacy.DESCRIPTION in withheld:
            if facts.pop("budget", None) is not None:
                privacy.note(left_out={privacy.DESCRIPTION})
            if facts.pop("description", None) is not None and not facts.get("payee"):
                facts["name"] = "Transaction"
            if facts.pop("memo", None) is not None:
                privacy.note(left_out={privacy.DESCRIPTION})
        if anchor["kind"] == "schedule_item":
            facts["name"] = kinds.schedule_label(facts["name"], withheld)
        result.append(
            {
                **_safe_filters(anchor, withheld),
                "_facts": facts,
                "label": kinds.label(anchor["kind"], facts),
            }
        )
    return result


def _context(
    session: Session, row: AgentRequest
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    raw = plaintext(session, row.anchor_context_enc)
    if raw is None:
        return [], row.view
    data = json.loads(raw)
    return data["anchors"], data["view"]


def _visible_body(
    session: Session, row: AgentRequest, data: bytes, withheld: set[str]
) -> str | None:
    anchors = _context(session, row)[0] if privacy.AMOUNT in withheld else []
    return _text(plaintext(session, data), withheld, _known_amounts(anchors, withheld))


def _compact_query() -> Select[AgentRequest, str, bytes]:
    latest = (
        select(AgentRequestEntry.kind, AgentRequestEntry.body_enc)
        .where(AgentRequestEntry.request_id == AgentRequest.id, AgentRequestEntry.kind.in_(_PERSON))
        .order_by(AgentRequestEntry.seq.desc())
        .limit(1)
        .lateral()
    )
    return select(AgentRequest, latest.c.kind, latest.c.body_enc).join_from(
        AgentRequest, latest, true()
    )


def list_items(
    session: Session,
    *,
    status: RequestStatus | None = None,
    limit: int | None = 30,
    before: datetime | None = None,
    agent: bool = False,
    withheld: set[str] | None = None,
    reader: ApiToken | None = None,
    for_pins: bool = False,
    before_id: UUID | None = None,
    before_open: bool | None = None,
) -> list[RequestPreview]:
    status = status if status is not None else "queued" if agent else None
    query = _compact_query()
    if status is not None:
        query = query.where(AgentRequest.status == status)
    panel = reader is not None and reader.kind == "session"
    pins = for_pins and panel
    is_open = AgentRequest.status.in_(("queued", "claimed"))
    if pins:
        since = _instant(session) - timedelta(days=7)
        query = query.where(
            or_(
                AgentRequest.anchors.contains([{"kind": "transaction"}]),
                AgentRequest.anchors.contains([{"kind": "holding"}]),
            ),
            or_(
                is_open,
                and_(AgentRequest.status == "answered", AgentRequest.answered_at > since),
            ),
        )
    if before is not None and before_id is not None and panel:
        older = tuple_(AgentRequest.created_at, AgentRequest.id) < tuple_(before, before_id)
        if not pins and before_open is not None:
            query = query.where(or_(~is_open, older) if before_open else and_(~is_open, older))
        else:
            query = query.where(older)
    elif before is not None:
        query = query.where(AgentRequest.created_at < before)
    if agent and status == "queued":
        query = query.order_by(AgentRequest.queued_at, AgentRequest.id)
    else:
        if not pins:
            query = query.order_by(case((is_open, 0), else_=1))
        query = query.order_by(AgentRequest.created_at.desc(), AgentRequest.id.desc())
    items: list[RequestPreview] = []
    latest = aliased(
        AgentRequestEntry,
        select(AgentRequestEntry)
        .where(
            AgentRequestEntry.request_id == AgentRequest.id,
            AgentRequestEntry.kind.in_((*_PERSON, "answer")),
        )
        .order_by(AgentRequestEntry.seq.desc())
        .limit(1)
        .lateral(),
    )
    listed = (
        query.join_from(AgentRequest, latest, true())
        .add_columns(latest)
        .options(
            load_only(
                latest.kind, latest.body_enc, latest.at, latest.author_user, latest.author_token
            )
        )
        if reader is not None
        else query
    )
    withheld = withheld or set()
    for row, entry_kind, body, *messages in session.execute(listed.limit(limit)):
        anchors = (
            _context(session, row)[0] if reader is not None or privacy.AMOUNT in withheld else []
        )
        known = _known_amounts(anchors, withheld)
        item = _item(row, entry_kind, _text(plaintext(session, body), withheld, known))
        if reader is not None:
            latest_message = cast(AgentRequestEntry, messages[0])
            latest_text = plaintext(session, latest_message.body_enc)
            if (
                latest_text is not None
                and latest_message.kind == "answer"
                and privacy.DESCRIPTION not in withheld
            ):
                # Remove markup before scrubbing amounts that span formatting boundaries.
                latest_text = " ".join(
                    "".join(_markdown_text(_ANSWER_MARKDOWN.parse(latest_text))).split()
                )
            item = _conversation_item(
                item,
                row,
                latest_message,
                reader,
                anchors,
                withheld,
                _text(latest_text, withheld, known),
            )
        if panel:
            transaction_ids = dict.fromkeys(
                anchor["transaction_id"]
                for anchor in row.anchors
                if anchor["kind"] == "transaction"
            )
            item = PanelItem(
                **item.model_dump(),
                transaction_ids=list(transaction_ids),
                holdings=_holding_pins(session, row) if pins else [],
                seen_at=row.seen_at,
                answered_at=row.answered_at,
            )
        items.append(item)
    return items


def _conversation_item(
    item: RequestPreview,
    row: AgentRequest,
    latest: AgentRequestEntry,
    reader: ApiToken,
    anchors: list[dict[str, Any]],
    withheld: set[str],
    text: str | None,
) -> CompactItem:
    subject = _safe_anchors(anchors[:1], withheld)
    person = latest.kind in _PERSON
    return CompactItem(
        **item.model_dump(),
        subject=subject[0]["label"] if subject else None,
        subject_more=max(0, len(row.anchors) - 1),
        last_text=text[:120] if text is not None else None,
        last_from="person" if person else "agent",
        last_own=(
            (person and latest.author_user == reader.user_id)
            if reader.kind == "session"
            else latest.author_token == reader.id
        ),
        last_at=latest.at,
    )


def _holding_pins(session: Session, row: AgentRequest) -> list[HoldingPin]:
    """The holdings a thread is about (#1341 2c): the symbol lives in the
    encrypted anchor context, so only a thread with a holding anchor is
    read."""
    if not any(anchor["kind"] == "holding" for anchor in row.anchors):
        return []
    held = dict.fromkeys(
        (anchor.get("account_id"), anchor["symbol"])
        for anchor in _context(session, row)[0]
        if anchor["kind"] == "holding"
    )
    return [HoldingPin(account_id=account, symbol=symbol) for account, symbol in held]


def compact_item(session: Session, request_id: UUID) -> RequestPreview | None:
    found = session.execute(_compact_query().where(AgentRequest.id == request_id)).one_or_none()
    if found is None:
        return None
    row, entry_kind, body = found
    return _item(row, entry_kind, plaintext(session, body))


def summary(session: Session) -> Summary:
    counts = session.execute(
        select(
            func.count().filter(AgentRequest.status == "queued"),
            func.count().filter(AgentRequest.status == "claimed"),
            func.count().filter(
                and_(AgentRequest.status == "answered", AgentRequest.seen_at.is_(None))
            ),
        ).select_from(AgentRequest)
    ).one()
    return Summary(
        queued=counts[0],
        claimed=counts[1],
        answered_unseen=counts[2],
        agent=settings.agent(session),
    )


def _row(session: Session, request_id: UUID, *, lock: bool = False) -> AgentRequest:
    query = select(AgentRequest).where(AgentRequest.id == request_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = session.scalar(query)
    if row is None:
        raise RequestError(404, "Agent request not found")
    return row


def _claim(session: Session, request_id: UUID) -> AgentRequestClaim | None:
    return session.scalar(
        select(AgentRequestClaim).where(
            AgentRequestClaim.request_id == request_id, AgentRequestClaim.ended_at.is_(None)
        )
    )


def _latest_person(session: Session, request_id: UUID) -> AgentRequestEntry:
    return session.scalars(
        select(AgentRequestEntry)
        .where(AgentRequestEntry.request_id == request_id, AgentRequestEntry.kind.in_(_PERSON))
        .order_by(AgentRequestEntry.seq.desc())
        .limit(1)
    ).one()


def _thread(session: Session, request_id: UUID) -> list[tuple[AgentRequestEntry, str | None]]:
    return [
        (entry, name)
        for entry, name in session.execute(
            select(AgentRequestEntry, User.display_name)
            .outerjoin(User, AgentRequestEntry.author_user == User.id)
            .where(AgentRequestEntry.request_id == request_id)
            .order_by(AgentRequestEntry.seq)
        )
    ]


def _claims(session: Session, request_id: UUID) -> list[AgentRequestClaim]:
    return list(
        session.scalars(
            select(AgentRequestClaim)
            .where(AgentRequestClaim.request_id == request_id)
            .order_by(AgentRequestClaim.claimed_at)
        )
    )


def _reported_changes(session: Session, entry: AgentRequestEntry) -> list[Change]:
    raw = plaintext(session, entry.changes_enc)
    return [Change.model_validate(item) for item in json.loads(raw)] if raw is not None else []


def _reference(
    session: Session,
    ref: Ref,
    *,
    withheld: set[str] | None = None,
) -> ResolvedRef | None:
    try:
        resolved = kinds.ref_label(session, ref, withheld=withheld)
    except InvalidToken:
        if not key_matches_database(session):
            raise RequestError(503, "The encryption key cannot read this database") from None
        return None
    if resolved is None:
        return None
    canonical, label = resolved
    if withheld and privacy.AMOUNT in withheld and canonical.kind != "transaction":
        label = kinds.scrub_label_amounts(label)
    return ResolvedRef(kind=canonical.kind, id=canonical.id, label=label)


def _qualify_labels(
    session: Session,
    items: Sequence[ResolvedRef | ReportedChange],
    *,
    withheld: set[str],
    account_names: dict[tuple[str, UUID], str | None] | None = None,
) -> None:
    account_names = account_names if account_names is not None else {}
    by_label: dict[str, set[tuple[str, UUID]]] = defaultdict(set)
    for item in items:
        if item.label is not None:
            by_label[item.label].add((item.kind, item.id))
    for item in items:
        if item.label is not None and len(by_label[item.label]) > 1 and item.kind != "payee":
            key = (item.kind, item.id)
            if key not in account_names:
                name = kinds.ref_account_name(session, Ref(kind=item.kind, id=item.id))
                if name and privacy.AMOUNT in withheld:
                    name = kinds.scrub_label_amounts(name)
                account_names[key] = name
            if name := account_names[key]:
                item.label = f"{item.label} · {name}"


def _unreported_refs(
    session: Session,
    entry: AgentRequestEntry,
    refs: list[ResolvedRef],
    transaction_ids: dict[UUID, UUID | None],
) -> list[ResolvedRef]:
    kinds_in_refs = {ref.kind for ref in refs}
    reported = {
        (change.kind, change.id)
        for change in _reported_changes(session, entry)
        if change.kind in kinds_in_refs
    }
    # Only transaction IDs can redirect to another public ID. Resolve
    # those in one batch without fetching rows or building their labels.
    reported_tx_ids = {id_ for kind, id_ in reported if kind == "transaction"}
    unknown = reported_tx_ids - transaction_ids.keys()
    if unknown:
        exact = transaction_identity.resolve_many(session, unknown)
        public = transaction_identity.references(session, set(exact.values()))
        transaction_ids.update(
            {id_: public.get(exact[id_]) if id_ in exact else None for id_ in unknown}
        )
    canonical_reported = {
        (kind, transaction_ids[id_] if kind == "transaction" else id_) for kind, id_ in reported
    }
    return [ref for ref in refs if (ref.kind, ref.id) not in canonical_reported]


def _render(
    session: Session,
    row: AgentRequest,
    *,
    withheld: set[str] | None = None,
    thread: list[tuple[AgentRequestEntry, str | None]] | None = None,
) -> tuple[str, str]:
    withheld = withheld or set()
    thread = thread if thread is not None else _thread(session, row.id)
    if row.status == "claimed" and row.claimed_at is not None:
        thread = [(entry, name) for entry, name in thread if entry.at <= row.claimed_at]
    latest = next(entry for entry, _ in reversed(thread) if entry.kind in _PERSON)
    anchors, view = _context(session, row)
    known = _known_amounts(anchors, withheld)
    body = _text(plaintext(session, latest.body_enc), withheld, known) or "(message unavailable)"
    earlier = [
        (
            entry.kind,
            _text(plaintext(session, entry.body_enc), withheld, known) or "(message unavailable)",
        )
        for entry, _ in thread
        if entry.id != latest.id
    ]
    if view is not None:
        view = _safe_filters(view, withheld)
    return prompts.render(
        latest.mode or row.mode, _safe_anchors(anchors, withheld), body, view, earlier
    )


def _out(
    session: Session,
    row: AgentRequest,
    withheld: set[str] | None = None,
    *,
    reader: ApiToken | None = None,
) -> RequestOut:
    withheld = withheld or set()
    thread = _thread(session, row.id)
    messages = [entry for entry, _ in thread if entry.kind in _PERSON]
    latest = messages[-1]
    messages.sort(key=lambda entry: entry.at)
    active = _claim(session, row.id) if row.status == "claimed" else None
    anchors, view = _context(session, row)
    known = _known_amounts(anchors, withheld)
    answered_claims = (
        {
            (claim.ended_at, claim.token_id): claim.claimed_at
            for claim in _claims(session, row.id)
            if claim.ended_by == "answer"
        }
        if any(entry.kind == "answer" for entry, _ in thread)
        else {}
    )
    reader_user_id = reader.user_id if reader is not None and reader.kind == "session" else None
    entries = []
    references: dict[tuple[str, UUID], ResolvedRef | None] = {}
    transaction_ids: dict[UUID, UUID | None] = {}
    account_names: dict[tuple[str, UUID], str | None] = {}
    for entry, author in thread:
        refs = []
        for stored in entry.refs or []:
            ref = Ref.model_validate(stored)
            key = (ref.kind, ref.id)
            if key not in references:
                references[key] = _reference(session, ref, withheld=withheld)
                if ref.kind == "transaction":
                    resolved = references[key]
                    transaction_ids[ref.id] = resolved.id if resolved is not None else None
            if resolved := references[key]:
                refs.append(resolved)
        if reader_user_id is not None and entry.kind == "answer" and refs:
            refs = [
                ref.model_copy() for ref in _unreported_refs(session, entry, refs, transaction_ids)
            ]
            _qualify_labels(session, refs, withheld=withheld or set(), account_names=account_names)
        claimed_at = (
            answered_claims.get((entry.at, entry.author_token))
            if entry.author_token is not None and entry.kind == "answer"
            else None
        )
        entries.append(
            {
                "id": entry.id,
                "seq": entry.seq,
                "at": entry.at,
                "kind": entry.kind,
                "author_name": author,
                "text": _text(plaintext(session, entry.body_enc), withheld, known),
                "refs": refs,
                "suggested_change": _text(
                    plaintext(session, entry.suggested_change_enc), withheld, known
                ),
                "mode": entry.mode,
                "outcome": entry.outcome,
                "own": (reader_user_id is not None and entry.author_user == reader_user_id)
                if entry.kind in _PERSON
                else None,
                "worked_seconds": int((entry.at - claimed_at).total_seconds())
                if claimed_at is not None
                else None,
                "in_reply_to": _message_before(messages, claimed_at),
            }
        )
    asker = session.scalar(select(User.display_name).where(User.id == row.created_by))
    prompt = plaintext(session, row.prompt_enc)
    if prompt is not None and withheld:
        prompt, _ = _render(session, row, withheld=withheld, thread=thread)
    return RequestOut.model_validate(
        {
            **_item(
                row, latest.kind, _visible_body(session, row, latest.body_enc, withheld)
            ).model_dump(),
            "anchors": [
                {key: value for key, value in anchor.items() if key != "_facts"}
                for anchor in _safe_anchors(anchors, withheld)
            ],
            "view": _safe_filters(view, withheld) if view is not None else None,
            "asker_name": asker,
            "prompt": prompt,
            "prompt_version": row.prompt_version,
            "claim_id": active.id if active is not None else None,
            "working_on": _message_before(messages, active.claimed_at) if active else None,
            "claimed_by": row.claimed_by,
            "claimed_at": row.claimed_at,
            "lease_until": row.lease_until,
            "answered_at": row.answered_at,
            "outcome": row.outcome,
            "seen_at": row.seen_at,
            "entries": entries,
        }
    )


def _message_before(messages: list[AgentRequestEntry], at: datetime | None) -> UUID | None:
    if at is None:
        return None
    index = bisect_left(messages, at, key=lambda entry: entry.at)
    return messages[index - 1].id if index else None


def get_request(
    session: Session,
    request_id: UUID,
    *,
    withheld: set[str] | None = None,
    reader: ApiToken | None = None,
) -> RequestOut:
    return _out(session, _row(session, request_id), withheld, reader=reader)


def _append(
    session: Session, row: AgentRequest, kind: str, text: str, now: datetime, **details: Any
) -> AgentRequestEntry:
    # Every append to an existing thread takes the user's request row lock.
    last = session.scalar(
        select(func.max(AgentRequestEntry.seq)).where(AgentRequestEntry.request_id == row.id)
    )
    entry = AgentRequestEntry(
        id=uuid4(),
        request_id=row.id,
        seq=(last or 0) + 1,
        at=now,
        kind=kind,
        body_enc=crypto.encrypt(text),
        **details,
    )
    session.add(entry)
    session.flush()
    return entry


def _audit(
    session: Session, row: AgentRequest, action: str, token: ApiToken | None, **after: Any
) -> None:
    audit.record(
        session,
        actor_token_id=token.id if token is not None else None,
        action=f"agent_request.{action}",
        entity_type=_REQUEST,
        entity_id=row.id,
        after={"status": row.status, "mode": row.mode, **after},
    )


def _notify(session: Session, row: AgentRequest, reason: str) -> None:
    notify(session, "request", {"id": str(row.id), "status": row.status, "reason": reason})


def _queued_event(session: Session, row: AgentRequest, *, follow_up: bool) -> None:
    events.emit(
        session,
        type_="agent_request.queued",
        entity_type=_REQUEST,
        entity_id=row.id,
        payload={
            "request_id": str(row.id),
            "mode": row.mode,
            "kinds": list(dict.fromkeys(anchor["kind"] for anchor in row.anchors)),
            "follow_up": follow_up,
        },
    )


def _new(
    session: Session,
    token: ApiToken,
    *,
    anchors: list[dict[str, Any]],
    mode: str,
    text: str,
    view: dict[str, Any] | None,
    resent_from: UUID | None = None,
) -> RequestOut:
    now = _instant(session)
    prompt, version = prompts.render(mode, anchors, text, view, [])
    row = AgentRequest(
        id=uuid4(),
        mode=mode,
        status="queued",
        created_by=token.user_id,
        created_at=now,
        queued_at=now,
        # IDs and kind enums can be indexed without decrypting. Keep the
        # resolved labels, person-entered filters and ledger facts encrypted.
        anchors=[
            {key: value for key, value in anchor.items() if key == "kind" or key.endswith("_id")}
            for anchor in anchors
        ],
        view={"route": view["route"]} if view else None,
        anchor_context_enc=crypto.encrypt_json({"anchors": anchors, "view": view}),
        prompt_enc=crypto.encrypt(prompt),
        prompt_version=version,
    )
    session.add(row)
    session.flush()
    _append(session, row, "question", text, now, mode=mode, author_user=token.user_id)
    if resent_from is None:
        _audit(session, row, "create", token)
    else:
        _audit(session, row, "resend", token, resent_from=str(resent_from))
    _queued_event(session, row, follow_up=False)
    _notify(session, row, "created" if resent_from is None else "resent")
    return _out(session, row, reader=token)


def create(session: Session, token: ApiToken, body: CreateIn) -> RequestOut:
    anchors = [kinds.snapshot(session, anchor, i) for i, anchor in enumerate(body.anchors, 1)]
    return _new(
        session,
        token,
        anchors=anchors,
        mode=body.mode,
        text=body.text,
        view=body.view.model_dump(mode="json", exclude_none=True) if body.view else None,
    )


def _held(
    session: Session, request_id: UUID, token: ApiToken, claim_id: UUID
) -> tuple[AgentRequest, AgentRequestClaim, datetime]:
    row = _row(session, request_id, lock=True)
    now = _instant(session)
    if (
        row.status != "claimed"
        or row.claimed_by != token.id
        or (row.lease_until is None or row.lease_until <= now)
    ):
        raise RequestError(409, "This token does not hold the current claim")
    claim = _claim(session, request_id)
    if claim is None or claim.id != claim_id:
        raise RequestError(409, "This token does not hold the current claim")
    return row, claim, now


def claim(
    session: Session, request_id: UUID, token: ApiToken, *, withheld: set[str] | None = None
) -> RequestOut:
    row = _row(session, request_id, lock=True)
    now = _instant(session)
    if (
        row.status == "claimed"
        and row.claimed_by == token.id
        and (row.lease_until is not None and row.lease_until > now)
    ):
        return _out(session, row, withheld)
    if row.status != "queued":
        raise RequestError(409, "This agent request is not queued")
    if plaintext(session, row.prompt_enc) is None:
        raise RequestError(409, "This agent request's prompt is unreadable")
    session.add(AgentRequestClaim(id=uuid4(), request_id=row.id, token_id=token.id, claimed_at=now))
    row.status = "claimed"
    row.claimed_by = token.id
    row.claimed_at = now
    row.lease_until = now + LEASE
    _audit(session, row, "claim", token)
    _notify(session, row, "claimed")
    return _out(session, row, withheld)


def activity(
    session: Session, request_id: UUID, token: ApiToken, body: ActivityIn
) -> AgentActivityOut:
    row, _, now = _held(session, request_id, token, body.claim_id)
    count = session.scalar(
        select(func.count())
        .select_from(AgentRequestEntry)
        .where(AgentRequestEntry.request_id == row.id, AgentRequestEntry.kind == "activity")
    )
    if count is not None and count >= 50:
        raise RequestError(422, "This agent request already has 50 activity lines")
    _append(session, row, "activity", body.text, now, author_token=token.id)
    row.lease_until = now + LEASE
    _audit(session, row, "activity", token)
    _notify(session, row, "activity")
    return AgentActivityOut(id=row.id, status="claimed", lease_until=row.lease_until)


def _close(row: AgentRequest, claim_row: AgentRequestClaim, reason: str, ended: datetime) -> None:
    claim_row.ended_at = ended
    claim_row.ended_by = reason
    row.status = "answered" if reason == "answer" else "queued"
    row.claimed_by = None
    row.claimed_at = None
    row.lease_until = None


def _queue(
    session: Session,
    row: AgentRequest,
    now: datetime,
    *,
    render: bool = False,
    claimed_at: datetime | None = None,
) -> None:
    latest = _latest_person(session, row.id)
    row.status = "queued"
    row.mode = latest.mode or row.mode
    row.queued_at = now
    row.seen_at = None
    row.seen_by = None
    if render or (claimed_at is not None and latest.at > claimed_at):
        prompt, row.prompt_version = _render(session, row)
        row.prompt_enc = crypto.encrypt(prompt)
    _queued_event(session, row, follow_up=latest.kind == "reply")


def release(session: Session, request_id: UUID, token: ApiToken, body: ReleaseIn) -> StatusOut:
    row, claim_row, now = _held(session, request_id, token, body.claim_id)
    _close(row, claim_row, "release", now)
    if body.reason:
        _append(session, row, "system", body.reason, now, author_token=token.id)
    _queue(session, row, now, claimed_at=claim_row.claimed_at)
    _audit(session, row, "release", token)
    _notify(session, row, "released")
    return StatusOut(id=row.id, status="queued")


def answer(session: Session, request_id: UUID, token: ApiToken, body: AnswerIn) -> AnswerOut:
    row, claim_row, now = _held(session, request_id, token, body.claim_id)
    if row.mode == "change" and body.changes is None:
        raise RequestError(422, "A change request needs a changes list, even if it is empty")
    if row.mode == "change" and body.suggested_change is not None:
        raise RequestError(422, "A suggested change belongs on an answer to a question")
    refs: list[dict[str, Any]] = []
    dropped: list[Ref] = []
    for ref in body.refs or []:
        resolved = _reference(session, ref)
        if resolved is None:
            dropped.append(ref)
        else:
            refs.append({"kind": resolved.kind, "id": str(resolved.id)})
    changes = (
        crypto.encrypt(json.dumps([change.model_dump(mode="json") for change in body.changes]))
        if body.changes is not None
        else None
    )
    _append(
        session,
        row,
        "answer",
        body.text,
        now,
        author_token=token.id,
        refs=refs,
        changes_enc=changes,
        mode=row.mode,
        outcome=body.outcome,
        suggested_change_enc=crypto.encrypt(body.suggested_change)
        if body.suggested_change
        else None,
    )
    _close(row, claim_row, "answer", now)
    row.status = "answered"
    row.outcome = body.outcome
    row.answered_at = now
    row.seen_at = None
    row.seen_by = None
    events.emit(
        session,
        type_="agent_request.answered",
        entity_type=_REQUEST,
        entity_id=row.id,
        payload={
            "request_id": str(row.id),
            "mode": row.mode,
            "outcome": body.outcome,
            "reported_changes": len(body.changes or []),
        },
    )
    latest = _latest_person(session, row.id)
    if latest.at > claim_row.claimed_at:
        _queue(session, row, now, render=True)
    _audit(session, row, "answer", token, outcome=body.outcome)
    _notify(session, row, "answered")
    return AnswerOut.model_validate({"id": row.id, "status": row.status, "dropped_refs": dropped})


def reply(session: Session, request_id: UUID, token: ApiToken, body: ReplyIn) -> RequestOut:
    row = _row(session, request_id, lock=True)
    if row.status in ("expired", "cleared"):
        raise RequestError(409, "Resend this request to send it again")
    now = _instant(session)
    latest = _latest_person(session, row.id)
    mode = body.mode or latest.mode or row.mode
    _append(session, row, "reply", body.text, now, mode=mode, author_user=token.user_id)
    if row.status == "answered":
        _queue(session, row, now, render=True)
    elif row.status == "queued":
        row.mode = mode
        prompt, row.prompt_version = _render(session, row)
        row.prompt_enc = crypto.encrypt(prompt)
    _audit(session, row, "reply", token)
    _notify(session, row, "reply")
    return _out(session, row, reader=token)


def seen(session: Session, request_id: UUID, token: ApiToken, answer_id: UUID) -> RequestOut:
    row = _row(session, request_id, lock=True)
    if row.status == "answered" and row.seen_at is None:
        latest = session.scalar(
            select(AgentRequestEntry.id)
            .where(AgentRequestEntry.request_id == request_id, AgentRequestEntry.kind == "answer")
            .order_by(AgentRequestEntry.seq.desc())
            .limit(1)
        )
        if latest == answer_id:
            row.seen_at = _instant(session)
            row.seen_by = token.user_id
            _audit(session, row, "seen", token)
            _notify(session, row, "seen")
    return _out(session, row, reader=token)


def resend(session: Session, request_id: UUID, token: ApiToken) -> RequestOut:
    row = _row(session, request_id)
    if row.status not in ("expired", "cleared"):
        raise RequestError(409, "Only a cleared or expired request can be resent")
    entry = _latest_person(session, row.id)
    text = plaintext(session, entry.body_enc)
    anchors, view = _context(session, row)
    if text is None or not anchors:
        raise RequestError(409, "This agent request's message or anchors are unreadable")
    return _new(
        session,
        token,
        anchors=anchors,
        mode=entry.mode or row.mode,
        text=text,
        view=view,
        resent_from=row.id,
    )


def clear(session: Session, token: ApiToken) -> int:
    rows = list(
        session.scalars(
            select(AgentRequest)
            .where(AgentRequest.status == "queued")
            .order_by(AgentRequest.id)
            .with_for_update()
        )
    )
    for row in rows:
        row.status = "cleared"
        _audit(session, row, "clear", token)
        _notify(session, row, "cleared")
    return len(rows)


def sweep(session: Session) -> None:
    now = _instant(session)
    expiry = now - timedelta(days=settings.presentation(session).agent_ui_expire_days)
    due = list(
        session.scalars(
            select(AgentRequest)
            .where(
                or_(
                    and_(AgentRequest.status == "claimed", AgentRequest.lease_until <= now),
                    and_(AgentRequest.status == "queued", AgentRequest.queued_at <= expiry),
                )
            )
            .order_by(AgentRequest.id)
            .with_for_update(skip_locked=True)
        )
    )
    for row in due:
        if row.status == "queued":
            row.status = "expired"
            _audit(session, row, "expire", None)
            _notify(session, row, "expired")
        else:
            claim_row = _claim(session, row.id)
            assert claim_row is not None and row.lease_until is not None
            _append(session, row, "system", "Released: the agent stopped responding", now)
            _close(row, claim_row, "lapse", row.lease_until)
            _queue(session, row, now, claimed_at=claim_row.claimed_at)
            _audit(session, row, "lease_lapsed", None)
            _notify(session, row, "lease_lapsed")


def sweep_job() -> None:
    with get_sessionmaker()() as session:
        sweep(session)
        session.commit()
