"""Categorization pipeline (DESIGN §11): deterministic memory first, model
only for misses; results auto-apply with full provenance — pending rows in
place, posted rows via reversal+replacement corrections (origin=rule).

The deterministic pass learns from accepted (posted) history only — every
human correction becomes the payee's memory, so corrections improve the hit
rate with no model in the loop. Pending rows never seed it: an AI guess
nobody has confirmed must not launder into "deterministic" for the next
transaction.

A model answer is applied only at or above ``ai_min_confidence`` (decision
141); below it the row stays uncategorized, which is what puts a bank-sync
row in front of the user for review (§4).

What goes to the model is bounded and remembered (#776, decision 161): the
automatic pass sends at most ``ai_daily_limit`` rows per ledger day, newest
first, never the same row twice with one provider and model
(``ai_category_asks``), and ``ask`` is the route a person or an agent takes
to have the model look at rows they choose, categorized or not. An ask by an
API token counts toward the same daily limit and stops at it, dry runs
included; a person signed in to the web app is not limited (#876).

No database transaction is open while Purser waits on the provider (#872):
the pass and ``ask`` read what a request needs and commit, send it, then
record the answer in a short transaction of its own. A category is applied
under the row's lock only if the row still reads as it was sent.
"""

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import (
    ColumnElement,
    Connection,
    DateTime,
    Engine,
    and_,
    any_,
    case,
    cast,
    exists,
    func,
    literal,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID, distinct_on
from sqlalchemy.orm import Session, aliased, selectinload

from purser import ai_providers, appsettings, audit, clock, inert, lineage, voids
from purser import rules as rules_service
from purser.config import Settings
from purser.core import rules as core_rules
from purser.db import id_in
from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME
from purser.ledger import BALANCE_ADJUSTMENTS_PATH, CATEGORY_TYPES, LedgerError
from purser.logging import get_logger
from purser.models import (
    Account,
    AiCategoryAsk,
    ApiToken,
    LtreeType,
    Posting,
    Transaction,
)

if TYPE_CHECKING:
    from purser.transfers import SuppressedPairs

log = get_logger(__name__)

UNCATEGORIZED_PATHS = (UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME)

# What sent a row to the model (ai_category_asks.trigger, decision 161): the
# automatic pass, or a request for chosen rows (``ask``). ``ai_daily_limit``
# bounds the pass and a request by an API token together (#876): their asks
# are ``counted``; a request by a person signed in to the web app is not.
TRIGGER_AUTO = "auto"
TRIGGER_REQUEST = "request"
# ai_category_asks.outcome: what became of one provider answer.
ASK_APPLIED = "applied"
ASK_UNCHANGED = "unchanged"
ASK_BELOW_CONFIDENCE = "below_confidence"
ASK_NO_ANSWER = "no_answer"
ASK_REFUSED = "refused"
ASK_TRANSFER = ai_providers.TRANSFER_ANSWER
# The most rows one ``ask`` call takes: each is one provider request inside
# the call, so the bound is what keeps a call's duration and cost in sight.
MAX_ASK_TRANSACTIONS = 100
# pg_try_advisory_lock(AI_ASK_LOCK, 0): one automatic pass at a time reads
# the day's count and asks the model, so two passes that overlap (the
# post-sync pass and POST /categorize/run) cannot both spend the same budget.
# The pass that does not get it asks nothing and reports its rows deferred.
# An ask by an API token takes no lock: it reads the count before each
# request, as the pass does (#876).
# A session lock on a connection of its own, held for the pass: the pass
# commits around every provider request (#872), which would end a
# transaction-scoped lock, and an idle connection holds back no event.
AI_ASK_LOCK = 1347773015


def not_balance_adjustment() -> ColumnElement[bool]:
    """SQL: ``accounts.path`` is outside the balance-adjustments subtree
    (#983), which payee memory never learns and the AI is never offered
    (#1006)."""
    return ~Account.path.op("<@")(cast(literal(BALANCE_ADJUSTMENTS_PATH), LtreeType()))


def _account_ids(*conditions: ColumnElement[bool]) -> ColumnElement[Any]:
    """SQL: the ids of the accounts ``conditions`` hold for, as one array the
    query computes once. Payee memory compares its legs with it
    (``= ANY``) rather than joining ``accounts``: joined, a plan Postgres
    reuses for the statement can walk the payee's whole history once per
    category (a few hundred milliseconds a row at import)."""
    ids = select(func.array_agg(Account.id)).where(*conditions).scalar_subquery()
    return cast(ids, ARRAY(UUID))


def _choice_time() -> ColumnElement[Any]:
    """SQL: when the enclosing query's ``transactions`` row had its category
    chosen, as far as the ledger knows: its ``created_at`` (a posted row's
    category changes only by a correction, whose replacement is created at
    that moment), except for a row a file import created that nobody has
    corrected since (origin ``import``, no fetch, not a replacement): the
    file's category was chosen whenever the file's owner chose it, so the
    row counts by its date. History imported after a person's correction
    then never outranks the correction by its import time (#1134)."""
    file_row = and_(
        Transaction.origin == "import",
        Transaction.source_fetch_id.is_(None),
        Transaction.reverses_id.is_(None),
    )
    return case(
        (file_row, cast(Transaction.date, DateTime(timezone=True))),
        else_=Transaction.created_at,
    )


def _remembered() -> tuple[ColumnElement[bool], ...]:
    """SQL: the enclosing query's ``transactions`` row and ``postings`` leg
    are a category payee memory reads: an accepted flat row as it stands."""
    categories = _account_ids(
        Account.is_virtual.is_(True),
        # Categories only: a trade's cash leg on a system account
        # (equity.securities, decision 103) is not what a payee is spent on.
        Account.type.in_(CATEGORY_TYPES),
        Account.path.not_in(UNCATEGORIZED_PATHS),
        # A balance adjustment (#983) is how a line was booked, not what the
        # payee is: a later fee of that payee would be born outside spending
        # and never asked about (#1006).
        not_balance_adjustment(),
    )
    return (
        Transaction.status == "posted",
        # The row as it stands: a correction's original and its reversal
        # are history, and a void's zero row and the row it voided say
        # nothing (decision 174).
        lineage.chain_head_clause(),
        ~voids.voided_clause(),
        Transaction.split_account_id.is_(None),
        Posting.account_id == any_(categories),
    )


def payee_memory(
    session: Session, payee_id: uuid.UUID, *, account: Account, inflow: bool
) -> uuid.UUID | None:
    """The category last chosen for this payee on ``account``, for money
    going the same way (``inflow``: money in), or None (#1134, decision
    212). With no such row on ``account``, the last choice on another
    account of the same type (a new card learns from the other cards, a
    checking row never from a brokerage account).

    "Last chosen" is the category most recently set on a matching row
    (``_choice_time``): a posted row is immutable, so a change of category is
    a correction whose replacement is created when the category is chosen.
    A file import's untouched row has no known set time and counts by its
    date. One row is enough.

    It reads accepted history only: posted flat rows as they stand now
    (chain heads, voided rows left out). Pending rows may carry AI
    suggestions nobody has confirmed. A split row says what the parts of
    one row are, not what the payee is (#1077)."""
    real_leg = aliased(Posting)
    same_type = _account_ids(Account.is_virtual.is_(False), Account.type == account.type)
    category_id = session.execute(
        select(Posting.account_id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(real_leg, real_leg.transaction_id == Transaction.id)
        .where(
            # Across the alias group (#174): a retroactive rename points
            # several raw payees at one friendly payee, and memory reads all
            # of their rows.
            Transaction.payee_id.in_(rules_service.alias_group(session, payee_id)),
            *_remembered(),
            # A flat row's one real leg: on this account or one of its type,
            # moving money the same way.
            real_leg.account_id == any_(same_type),
            real_leg.amount > 0 if inflow else real_leg.amount < 0,
        )
        .order_by(
            (real_leg.account_id == account.id).desc(),
            _choice_time().desc(),
            Transaction.date.desc(),
        )
        .limit(1)
    ).scalar()
    return category_id


def last_categories(
    session: Session, payee_ids: Collection[uuid.UUID], account: Account
) -> dict[uuid.UUID, tuple[datetime, str]]:
    """``{payee id: (when, category path)}``: the category last chosen for
    each payee on ``account`` itself, money in or out, for completing a payee
    before an amount is known (#1591). The rows ``payee_memory`` reads and its
    order; one entry per id, so a caller with merged payees keeps the latest."""
    real_leg = aliased(Posting)
    chosen = _choice_time()
    rows = session.execute(
        select(Transaction.payee_id, chosen, Account.path)
        .ext(distinct_on(Transaction.payee_id))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .join(real_leg, real_leg.transaction_id == Transaction.id)
        .where(
            id_in(Transaction.payee_id, payee_ids),
            *_remembered(),
            real_leg.account_id == account.id,
        )
        .order_by(Transaction.payee_id, chosen.desc(), Transaction.date.desc())
    )
    return {payee_id: (when, path) for payee_id, when, path in rows if payee_id is not None}


def _uncategorized_conditions(
    session: Session, *, only: uuid.UUID | None = None
) -> tuple[ColumnElement[bool], ...]:
    """SQL: the enclosing query's ``transactions`` row is one the pass may
    categorize. Uncategorized pending AND posted rows, chain heads only (a
    corrected row is never corrected twice, and its replacement carries the
    category). Split rows are left out (decision 87): they are read-only,
    and a category leg of one is not the row's category. So are rows on a
    closed account: it is read-only, and its posted rows cannot take a
    reversal+replacement correction (DESIGN §3.4). One predicate for the
    pass and for the counts ``status`` reports."""
    from purser import matching
    from purser.db import id_in

    holds = matching.scheduled_transfer_holds(session, only=None if only is None else [only])
    uncategorized_ids = select(Account.id).where(Account.path.in_(UNCATEGORIZED_PATHS))
    leg, real_leg, real_account = aliased(Posting), aliased(Posting), aliased(Account)
    return (
        Transaction.status.in_(["pending", "posted"]),
        Transaction.superseded_by.is_(None),
        lineage.chain_head_clause(),
        # A void's zero head keeps the original's category leg at zero;
        # nothing categorizes it (decision 174).
        ~voids.voided_clause(),
        Transaction.split_account_id.is_(None),
        ~id_in(Transaction.id, holds.keys()),
        exists().where(leg.transaction_id == Transaction.id, leg.account_id.in_(uncategorized_ids)),
        ~exists().where(
            real_leg.transaction_id == Transaction.id,
            real_account.id == real_leg.account_id,
            real_account.is_virtual.is_(False),
            real_account.closed_at.is_not(None),
        ),
    )


def _uncategorized_rows(session: Session) -> list[Transaction]:
    """The rows of ``_uncategorized_conditions``, newest first (transaction
    date, then creation time): when the model's daily budget does not cover
    them all, today's bank rows are asked before old imported history
    (decision 161)."""
    return list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(*_uncategorized_conditions(session))
            .order_by(Transaction.date.desc(), Transaction.created_at.desc(), Transaction.id.desc())
        ).scalars()
    )


def _load_row(session: Session, tx_id: uuid.UUID) -> Transaction | None:
    """The row as committed now, with what a provider request and the write
    of its answer read (postings and their accounts, the payee)."""
    return session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(Transaction.id == tx_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _still_uncategorized(session: Session, tx_id: uuid.UUID) -> bool:
    """Whether the row still meets ``_uncategorized_conditions``."""
    return (
        session.execute(
            select(Transaction.id).where(
                Transaction.id == tx_id, *_uncategorized_conditions(session, only=tx_id)
            )
        ).first()
        is not None
    )


def _asked(settings: Settings) -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row has an answer on
    record from the current provider and model (decision 161). A dry run's
    answer was never applied, so it is not one (#876)."""
    return exists().where(
        AiCategoryAsk.transaction_id == Transaction.id,
        AiCategoryAsk.provider == settings.ai_provider,
        AiCategoryAsk.model == (settings.ai_model or ""),
        AiCategoryAsk.dry_run.is_(False),
    )


def asked_today(session: Session) -> int:
    """How many rows the automatic pass and asks by an API token have sent
    to the provider this ledger day: the count ``ai_daily_limit`` is held
    against (decision 161, #876)."""
    return int(
        session.execute(
            select(func.count(AiCategoryAsk.id)).where(
                AiCategoryAsk.counted.is_(True),
                AiCategoryAsk.ledger_day == clock.ledger_today(),
            )
        ).scalar_one()
    )


def resets_at() -> str:
    """When the day's count starts again: the next midnight of the ledger
    day (the household time zone), ISO 8601 with its offset."""
    tomorrow = clock.ledger_today() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=clock.ledger_zone()).isoformat()


def provider_ready(settings: Settings) -> bool:
    """A provider and a model are chosen, so a row can be sent."""
    return settings.ai_provider != "none" and bool(settings.ai_model)


def status(session: Session) -> dict[str, Any]:
    """The provider setup (never the key) and what the automatic pass has
    done and has left (decision 161). ``waiting`` rows have not been asked
    with the current provider and model; ``unplaced`` rows have, and are
    still uncategorized. Rules and payee memory may still categorize a
    waiting row without the model, so ``waiting`` is the most that will be
    sent."""
    settings = appsettings.effective()
    conditions = _uncategorized_conditions(session)
    uncategorized = int(
        session.execute(
            select(func.count()).select_from(Transaction).where(*conditions)
        ).scalar_one()
    )
    unplaced = int(
        session.execute(
            select(func.count()).select_from(Transaction).where(*conditions, _asked(settings))
        ).scalar_one()
    )
    limit = int(settings.ai_daily_limit)
    asked = asked_today(session)
    return {
        "provider": settings.ai_provider,
        "model": settings.ai_model or "",
        "configured": settings.ai_provider != "none",
        "daily_limit": limit,
        "asked_today": asked,
        "remaining_today": max(0, limit - asked),
        "waiting": uncategorized - unplaced,
        "unplaced": unplaced,
    }


def fits(
    session: Session,
    tx: Transaction,
    category_id: uuid.UUID,
    *,
    pairs: "SuppressedPairs | None" = None,
) -> bool:
    """Whether an automatic answer of this category (or ``[account]``
    target) is an answer for this row: it fits the row's currency, its
    target is not a closed account (read-only, #1105, decision 201), and a
    real account would not make a transfer of a pair a person said is not a
    transfer (``transfers.machine_answer_refusal``, #386 review). Otherwise
    the answer counts as none, and the next tier tries."""
    from purser import transfers  # function-local, as in _apply_category

    target = session.get(Account, category_id)
    return (
        target is not None
        and target.closed_at is None
        and fits_currency(session, tx, category_id)
        and fits_securities_target(session, tx, category_id)
        and transfers.machine_answer_refusal(session, tx, category_id, pairs=pairs) is None
    )


def fits_securities_target(session: Session, tx: Transaction, category_id: uuid.UUID) -> bool:
    """A rule's "Securities trade" target (``equity.securities``, decision
    119) is an answer only for a row on a brokerage account whose holdings
    come from the feed. The rule's own scope says so when it is written; an
    account switched to hand-tracked holdings since then takes no answer."""
    from purser import ledger as ledger_service

    target = session.get(Account, category_id)
    if target is None or target.path != ledger_service.SECURITIES_PATH:
        return True
    real = next((p for p in tx.postings if not p.account.is_virtual), None)
    return real is not None and ledger_service.securities_trade_refusal(real.account) is None


def fits_currency(session: Session, tx: Transaction, category_id: uuid.UUID) -> bool:
    """Whether this row can take this category (or ``[account]`` target).

    v1 is single-currency per transaction (#361): ``_apply_category`` refuses
    a target of another currency, so the automated passes ask first and treat
    such a target as no answer for this row instead of failing the pass on it.
    """
    target = session.get(Account, category_id)
    real = next((p for p in tx.postings if not p.account.is_virtual), None)
    return (
        target is not None and real is not None and real.currency.strip() == target.currency.strip()
    )


def _apply_category(
    session: Session,
    tx: Transaction,
    category_id: uuid.UUID,
    *,
    provenance: dict[str, Any],
    actor_token_id: uuid.UUID | None,
    token: ApiToken | None,
    pairs: "SuppressedPairs | None" = None,
) -> Transaction:
    """Give ``tx`` this category (or ``[account]`` target) and return the
    row that carries it now: ``tx`` itself for a pending row, the replacement
    of a posted one, the transfer a conversion produced."""
    category = session.get(Account, category_id)
    assert category is not None
    from purser import ledger as ledger_service

    # The classifier and payee memory never book to a system account
    # (decision 103); a rule may mark a feed-holdings brokerage row as a
    # securities trade (equity.securities, decision 119).
    if provenance.get("source") == "rule" and category.path == ledger_service.SECURITIES_PATH:
        real = next((p for p in tx.postings if not p.account.is_virtual), None)
        if real is None:
            raise ledger_service.LedgerError("a securities trade needs one real leg")
        ledger_service.require_securities_trade_account(real.account)
    else:
        ledger_service.refuse_system_account(category)
    if not category.is_virtual:
        # A REAL account is the `[account]` transfer sugar (DESIGN §3.3): the
        # row becomes a one-sided transfer, not a differently-categorized flat.
        # Delegate — the leg-swap below assumes a virtual leg exists, which a
        # transfer has none of, and `recategorize_posted` builds a flat shape.
        # auto_pairing keeps row *selection* deterministic (§11 rule 5).
        from purser import transfers as transfers_service

        # convert_to_transfer takes the BARE path: `ledger.update_transaction`
        # strips the brackets via core.parse_transfer_target before calling it.
        transfer = transfers_service.convert_to_transfer(
            session,
            tx=tx,
            target_ref=category.path,
            token=token,
            auto_pairing=True,
            pairs=pairs,
        )
        if pairs is not None:
            pairs.forget(tx.id)  # a posted row converts into a new one (#497 review)
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=tx.id,
            after={"category": f"[{category.path}]", **provenance},
        )
        return transfer
    if tx.status == "posted":
        replacement = ledger_service.recategorize_posted(
            session, tx=tx, category_id=category_id, token=token, provenance=provenance
        )
        if pairs is not None:
            # The correction is a new row the memory has not mapped to its
            # lineage: read it again before the next check (#497 review).
            pairs.forget(tx.id)
        return replacement
    real_leg = next(p for p in tx.postings if not p.account.is_virtual)
    ledger_service.check_category_currency(real_leg.currency, category)
    virtual_leg = next(p for p in tx.postings if p.account.is_virtual)
    before_path = virtual_leg.account.path
    virtual_leg.account = category  # relationship, not FK (expire_on_commit=False)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=tx.id,
        before={"category": before_path},
        after={"category": category.path, **provenance},
    )
    return tx


def _try_apply(
    session: Session,
    tx: Transaction,
    category_id: uuid.UUID,
    *,
    provenance: dict[str, Any],
    actor_token_id: uuid.UUID | None,
    token: ApiToken | None,
    pairs: "SuppressedPairs | None" = None,
) -> bool:
    """``_apply_category`` for the pass, which goes on past a row that
    changed under it (#386 review): a concurrent merge or correction took it
    (``ledger.RowChanged``, seen under the row lock before anything is
    written), or an '[account]' answer turned into one that would undo "not
    a transfer" after the pre-check (``transfers.MachineAnswerRefused``), or
    the row or the '[account]' conversion's other row is one another writer
    holds — a person matching it, a sale linking it (``ledger.RowBusy``,
    decision 103): the row stays as it is for the next pass. Whether the
    category was applied."""
    from purser import ledger as ledger_service
    from purser import transfers as transfers_service

    try:
        # The pass may hold the balance watermark after a write, so it
        # never waits for a row (the lock order in ``matching``, #824 round
        # 5): a row a person is deciding a match on — whose hand-entry
        # category write will need the watermark — is skipped for the next
        # pass instead of closing a deadlock.
        ledger_service.lock_rows(session, [tx], skip_locked=True)
        if not _still_uncategorized(session, tx.id):
            # Categorized since the pass read it: the pass commits around
            # each provider request (#872), so a person may have got there
            # first. Theirs stands.
            return False
        _apply_category(
            session,
            tx,
            category_id,
            provenance=provenance,
            actor_token_id=actor_token_id,
            token=token,
            pairs=pairs,
        )
    except (
        ledger_service.RowBusy,
        ledger_service.RowChanged,
        transfers_service.MachineAnswerRefused,
    ) as exc:
        log.info("categorize.row_skipped", transaction_id=str(tx.id), reason=str(exc))
        return False
    return True


@dataclass
class _Offer:
    """Category paths and descriptions, loaded once per pass or call."""

    paths: list[str]
    descriptions: dict[str, str]


def _load_offer(session: Session) -> _Offer:
    options = list(
        session.execute(
            select(Account).where(
                Account.is_virtual.is_(True),
                Account.type.in_(CATEGORY_TYPES),
                Account.path.not_in(UNCATEGORIZED_PATHS),
                # Never offered (#1006): a row the model sends there would
                # leave spending unasked; only an import or a person puts
                # a line there.
                not_balance_adjustment(),
            )
        ).scalars()
    )
    paths = [a.path for a in options]
    descriptions = {a.path: a.description for a in options if a.description}
    return _Offer(paths=paths, descriptions=descriptions)


@dataclass(frozen=True)
class _Question:
    """What one provider request says about one row, read before the
    request so that nothing touches the database while it is on the wire
    (#872), and compared with the row again before its answer is written: a
    row that no longer reads the same takes no answer."""

    payee: str | None
    description: str | None
    amount: Decimal
    category: str | None  # the row's category leg now


def _question(tx: Transaction) -> _Question:
    real_leg = next((p for p in tx.postings if not p.account.is_virtual), None)
    virtual_leg = next((p for p in tx.postings if p.account.is_virtual), None)
    return _Question(
        payee=tx.payee.name if tx.payee else None,
        description=tx.description,
        amount=Decimal(real_leg.amount) if real_leg else Decimal(0),
        category=virtual_leg.account.path if virtual_leg else None,
    )


def _suggest(
    settings: Settings, question: _Question, offer: _Offer, client: httpx.Client | None
) -> ai_providers.Suggestion | None:
    """One provider request about one row. None: the reply was unparseable
    or outside the offered list. Raises AiProviderError when the provider
    gave no answer at all."""
    return ai_providers.suggest(
        settings,
        payee=question.payee,
        description=question.description,
        amount=question.amount,
        categories=offer.paths,
        category_descriptions=offer.descriptions,
        client=client,
    )


@dataclass(frozen=True)
class _Verdict:
    """What may be done with a model answer: apply it (``category`` set), or
    leave the row alone because the answer is below the bar (``threshold``)
    or refused (``reason``)."""

    outcome: str
    category: Account | None = None
    threshold: float | None = None
    reason: str | None = None


def _judge(
    session: Session,
    settings: Settings,
    tx: Transaction,
    suggestion: ai_providers.Suggestion,
) -> _Verdict:
    """A category must meet the confidence floor and fit the row's currency."""
    floor = float(settings.ai_min_confidence)
    if suggestion.confidence < floor:
        # The operator's floor (decision 141): a guess below it is not
        # applied, so the row stays uncategorized and needs review.
        log.info(
            "categorize.below_min_confidence",
            transaction_id=str(tx.id),
            target=suggestion.category_path,
            confidence=suggestion.confidence,
            threshold=floor,
        )
        return _Verdict(ASK_BELOW_CONFIDENCE, threshold=floor)
    category = session.scalar(
        select(Account).where(
            Account.path == suggestion.category_path,
            Account.is_virtual.is_(True),
            Account.type.in_(CATEGORY_TYPES),
        )
    )
    if category is None:
        return _Verdict(ASK_REFUSED, reason="the suggested category is no longer available")
    if not fits_currency(session, tx, category.id):
        log.info(
            "categorize.currency_mismatch",
            transaction_id=str(tx.id),
            target=suggestion.category_path,
        )
        return _Verdict(
            ASK_REFUSED, reason="the answer's currency is not the transaction's currency"
        )
    return _Verdict(ASK_APPLIED, category=category)


def _provenance(
    settings: Settings, suggestion: ai_providers.Suggestion, *, requested: bool
) -> dict[str, Any]:
    """The audit provenance of an applied model answer (§11 rule 2);
    ``requested`` marks one a person or an agent asked for (``ask``)."""
    provenance: dict[str, Any] = {
        "source": "ai",
        "model": suggestion.model,
        "provider": settings.ai_provider,
        "confidence": suggestion.confidence,
    }
    if requested:
        provenance["requested"] = True
    return provenance


def _record_ask(
    session: Session,
    tx_id: uuid.UUID,
    settings: Settings,
    *,
    trigger: str,
    outcome: str,
    suggestion: ai_providers.Suggestion | None,
    actor_token_id: uuid.UUID | None,
    counted: bool,
    dry_run: bool = False,
) -> None:
    """One provider answer on record (decision 161), against the row that
    was asked, with its ``categorize.ask`` audit row in the same
    transaction: each ask commits as it is made (#872), so its record and
    who asked never part, whatever happens to the rest of the pass or call.
    ``counted``: it counts toward the day's limit; ``dry_run``: a dry run,
    whose ``outcome`` is what applying it would have done (#876). Never
    called for a provider failure: that is not an answer."""
    ask = AiCategoryAsk(
        transaction_id=tx_id,
        ledger_day=clock.ledger_today(),
        provider=settings.ai_provider,
        model=str(settings.ai_model),
        trigger=trigger,
        outcome=outcome,
        suggested_path=suggestion.category_path if suggestion else None,
        confidence=suggestion.confidence if suggestion else None,
        counted=counted,
        dry_run=dry_run,
    )
    session.add(ask)
    after: dict[str, Any] = {
        "trigger": trigger,
        "provider": ask.provider,
        "model": ask.model,
        "outcome": outcome,
        "suggested_category": ask.suggested_path,
        "confidence": ask.confidence,
    }
    if dry_run:
        after["dry_run"] = True
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="categorize.ask",
        entity_type="categorize",
        entity_id=tx_id,
        after=after,
    )


@dataclass
class _AutoBudget:
    """What the automatic pass may still send today, and the rows it must
    not send again (decision 161)."""

    remaining: int
    # Rows with an answer on record from the current provider and model.
    asked: set[uuid.UUID]
    outcomes: dict[str, int] = field(default_factory=dict)
    # The connection holding AI_ASK_LOCK; None when the pass did not get it.
    lock: Connection | None = None

    def spend(self, outcome: str) -> None:
        self.remaining -= 1
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1

    def release(self) -> None:
        if self.lock is None:
            return
        lock, self.lock = self.lock, None
        try:
            lock.execute(text("SELECT pg_advisory_unlock(:ns, 0)"), {"ns": AI_ASK_LOCK})
        except Exception as exc:
            # Never hand a connection that may still hold the lock back to
            # the pool: closing it for good ends the lock with it, so the
            # pass has nothing left to report (and raising here, in the
            # pass's ``finally``, would hide what the pass itself raised).
            log.warning("categorize.lock_release_failed", error=type(exc).__name__)
            lock.invalidate()
        finally:
            lock.close()


def _open_budget(session: Session, settings: Settings) -> _AutoBudget:
    """Read the day's budget for this pass, under the lock that keeps two
    overlapping passes from both spending it, held until ``release`` at the
    end of the pass. Each ask is committed as it is made, so the next pass
    reads a true count even after this one failed part-way (#872). A pass
    that does not get the lock asks nothing."""
    bind = session.get_bind()
    engine = bind if isinstance(bind, Engine) else bind.engine
    budget = _AutoBudget(
        remaining=0,
        asked=set(),
        lock=engine.connect().execution_options(isolation_level="AUTOCOMMIT"),
    )
    try:
        assert budget.lock is not None
        locked = bool(
            budget.lock.execute(
                text("SELECT pg_try_advisory_lock(:ns, 0)"), {"ns": AI_ASK_LOCK}
            ).scalar_one()
        )
        if not locked:
            budget.release()  # unlocking a lock not held is a no-op
            log.info("categorize.pass_busy")
        budget.asked = set(
            session.execute(
                select(AiCategoryAsk.transaction_id)
                .join(Transaction, Transaction.id == AiCategoryAsk.transaction_id)
                .where(
                    AiCategoryAsk.provider == settings.ai_provider,
                    AiCategoryAsk.model == str(settings.ai_model),
                    AiCategoryAsk.dry_run.is_(False),
                    *_uncategorized_conditions(session),
                )
            ).scalars()
        )
        if locked:
            budget.remaining = max(0, int(settings.ai_daily_limit) - asked_today(session))
    except Exception:
        budget.release()
        raise
    return budget


def run(
    session: Session,
    *,
    token: ApiToken | None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Categorize uncategorized rows: deterministic pass first, model only
    for what that misses. Fully functional with no provider configured.

    Pending rows are edited in place; POSTED rows get the standard
    reversal+replacement correction (DESIGN §11 — auto-apply, owner decision
    2026-07-11), for the system actor (``token=None``, the scheduled pass)
    and a write principal alike (#436).

    The model part is bounded and remembered (decision 161): at most
    ``ai_daily_limit`` rows per ledger day reach the provider across every
    pass of the day, newest rows first; a row the current provider and model
    already answered about is not sent again (it counts ``unresolved``); and
    the rows the day's budget does not reach count ``deferred`` and stay
    uncategorized for a later day, as does a row another writer holds when
    it is reached: its lock is tried before it is sent, and it is not sent
    (#935). Every request made is recorded and counted, committed with its
    answer as it is made (#872). Rules and payee memory are not limited.

    A failing provider never breaks the run: the deterministic results
    survive, the affected transactions count as unresolved, and after the
    first provider failure the remainder of the run skips the provider
    entirely (a down endpoint must not cost one timeout per transaction).
    A failure is not an answer: it is neither recorded nor counted.
    """
    settings = appsettings.effective()
    stats = {"rule": 0, "deterministic": 0, "ai": 0, "unresolved": 0, "deferred": 0}
    actor_token_id = token.id if token else None
    # Loaded once per pass, like the offer below. This is also how rules
    # reach MANUAL and AGENT rows: they deliberately do NOT run inside
    # create_flat_transaction, because a caller who supplied an explicit
    # category has already decided (#174, decision 46).
    active_rules = rules_service.load_active(session)
    offer: _Offer | None = None
    budget: _AutoBudget | None = None
    provider_down = False
    # The "not a transfer" memory, read once for the whole pass (#386 review).
    from purser import transfers as transfers_service

    pairs = transfers_service.SuppressedPairs()
    rows = _uncategorized_rows(session)
    try:
        for tx in rows:
            real_leg = next((p for p in tx.postings if not p.account.is_virtual), None)
            if active_rules and real_leg is not None:
                rule = rules_service.first_match(
                    active_rules,
                    rules_service.TYPE_CATEGORIZE,
                    core_rules.Candidate(
                        account_id=str(real_leg.account_id),
                        amount=Decimal(real_leg.amount),
                        date=tx.date,
                        payee=tx.payee.name if tx.payee else None,
                        description=tx.description,
                    ),
                )
                if (
                    rule is not None
                    and rule.category_id is not None
                    and fits(session, tx, rule.category_id, pairs=pairs)
                ):
                    # Precedence: rule > payee memory > AI (DESIGN §11). A rule
                    # must be able to beat a WRONG memory — that is the "I keep
                    # correcting this, graduate it into a rule" path. A target of
                    # another currency, or an '[account]' that would link a pair a
                    # person rejected, is no answer here, so the next tier tries.
                    if _try_apply(
                        session,
                        tx,
                        rule.category_id,
                        provenance={"source": "rule", "rule_id": str(rule.id)},
                        actor_token_id=actor_token_id,
                        token=token,
                        pairs=pairs,
                    ):
                        rules_service.mark_applied(session, [rule.id])
                        stats["rule"] += 1
                    else:
                        stats["unresolved"] += 1
                    continue
                if rule is not None and rule.category_id is not None:
                    target = session.get(Account, rule.category_id)
                    if (
                        target is not None
                        and target.id != real_leg.account_id
                        and transfers_service.synced_account(target)
                        and fits_currency(session, tx, target.id)
                    ):
                        stats["unresolved"] += 1
                        continue

            if tx.payee_id is not None and real_leg is not None:
                remembered = payee_memory(
                    session, tx.payee_id, account=real_leg.account, inflow=real_leg.amount > 0
                )
                if remembered is not None and fits(session, tx, remembered, pairs=pairs):
                    applied = _try_apply(
                        session,
                        tx,
                        remembered,
                        provenance={"source": "deterministic", "basis": "payee_history"},
                        actor_token_id=actor_token_id,
                        token=token,
                        pairs=pairs,
                    )
                    stats["deterministic" if applied else "unresolved"] += 1
                    continue
            if not provider_ready(settings) or provider_down:
                stats["unresolved"] += 1
                continue
            if offer is None:
                offer = _load_offer(session)
            if budget is None:
                budget = _open_budget(session, settings)
            if tx.id in budget.asked:
                # This provider and model already answered about this row, and
                # it is still uncategorized: asking again buys the same answer.
                stats["unresolved"] += 1
                continue
            if budget.remaining > 0:
                # Asks by an API token spend the same count without this
                # pass's lock (#876): read it again before each request.
                budget.remaining = max(0, int(settings.ai_daily_limit) - asked_today(session))
            if budget.remaining <= 0:
                stats["deferred"] += 1
                continue
            outcome = _ask_auto(
                session,
                settings,
                tx,
                offer,
                client=client,
                actor_token_id=actor_token_id,
                token=token,
                pairs=pairs,
            )
            if outcome == _ROW_BUSY:
                stats["deferred"] += 1
            elif outcome == _PROVIDER_DOWN:
                provider_down = True
                stats["unresolved"] += 1
            elif outcome is not None:
                budget.spend(outcome)
                stats["ai" if outcome == ASK_APPLIED else "unresolved"] += 1
    finally:
        if budget is not None:
            budget.release()
    return stats


# What ``_ask_auto`` returns besides an ask outcome.
_ROW_BUSY = "busy"  # another writer held the row: it was not sent (#935)
_PROVIDER_DOWN = "provider_down"  # the provider failed: nothing recorded or counted


def _ask_auto(
    session: Session,
    settings: Settings,
    tx: Transaction,
    offer: _Offer,
    *,
    client: httpx.Client | None,
    actor_token_id: uuid.UUID | None,
    token: ApiToken | None,
    pairs: "SuppressedPairs",
) -> str | None:
    """The automatic pass's model tier for one row, in three steps so that
    no database transaction is open while the provider answers (#872):
    read the row and commit; ask; then, in a transaction of its own, write
    the answer with its ask record and commit. Returns the recorded outcome;
    ``_ROW_BUSY`` when another writer held the row before it was sent (its
    lock is tried first, so a busy row costs no request, #935);
    ``_PROVIDER_DOWN``; or None when the row stopped needing a category
    before it was sent, or was removed while the provider answered (nothing
    to record against)."""
    from purser import ledger as ledger_service

    tx_id = tx.id
    try:
        ledger_service.lock_rows(session, [tx], skip_locked=True)
    except ledger_service.RowBusy:
        # Held by another writer (a person deciding a match on it): not
        # sent, nothing recorded or spent, asked at a later pass.
        return _ROW_BUSY
    current = _load_row(session, tx_id)
    if current is None or not _still_uncategorized(session, tx_id):
        session.commit()
        return None
    question = _question(current)
    # End the transaction before the request: it would hold back every
    # events/poll and webhook delivery until the provider answered, and it
    # makes what the pass has written so far, and its asks, final.
    session.commit()
    try:
        suggestion = _suggest(settings, question, offer, client)
    except ai_providers.AiProviderError as exc:
        log.warning("categorize.provider_error", error=str(exc))
        return _PROVIDER_DOWN
    except inert.InertError:
        # An inert copy (decision 200): the AI step is off, as with no
        # provider; the rule and memory steps still run for every row.
        return _PROVIDER_DOWN
    # A transfer answer changes nothing, so record it even if the row
    # changed or another writer took its lock while the model was answering.
    outcome = ASK_NO_ANSWER
    if suggestion is not None and suggestion.category_path == ASK_TRANSFER:
        outcome = ASK_TRANSFER
    elif suggestion is not None:
        outcome = ASK_REFUSED
        try:
            ledger_service.lock_rows(session, [tx], skip_locked=True)
            now = _load_row(session, tx_id)
        except ledger_service.RowBusy:
            now = None
        if now is not None and _still_uncategorized(session, tx_id) and _question(now) == question:
            verdict = _judge(session, settings, now, suggestion)
            outcome = verdict.outcome
            if verdict.category is not None and not _try_apply(
                session,
                now,
                verdict.category.id,
                provenance=_provenance(settings, suggestion, requested=False),
                actor_token_id=actor_token_id,
                token=token,
                pairs=pairs,
            ):
                outcome = ASK_REFUSED
    # Keep a purge from deleting the transaction before the ask's foreign
    # key is written. FOR KEY SHARE still allows ordinary row edits.
    asked_row = (
        select(Transaction.id)
        .where(Transaction.id == tx_id)
        .with_for_update(read=True, key_share=True)
    )
    if session.scalar(asked_row) is None:
        session.commit()
        return None
    _record_ask(
        session,
        tx_id,
        settings,
        trigger=TRIGGER_AUTO,
        outcome=outcome,
        suggestion=suggestion,
        actor_token_id=actor_token_id,
        counted=True,
    )
    session.commit()
    return outcome


# --------------------------------------------------------------------------
# On request: ask the model about chosen rows (#776, decision 161)
# --------------------------------------------------------------------------

# Per-row outcomes of ``ask`` that are not also ai_category_asks outcomes.
RESULT_CHANGED = "changed"
RESULT_SKIPPED = "skipped"
RESULT_NOT_ASKED = "not_asked"
RESULT_OUTCOMES = (
    RESULT_CHANGED,
    ASK_UNCHANGED,
    ASK_BELOW_CONFIDENCE,
    ASK_NO_ANSWER,
    ASK_REFUSED,
    ASK_TRANSFER,
    RESULT_SKIPPED,
    RESULT_NOT_ASKED,
)
OVER_LIMIT = "today's AI limit was reached before this one was sent (see limit)"


class AskLimitReached(LedgerError):
    """Today's ``ai_daily_limit`` is used up, so an ask by an API token
    sends nothing; ``retry_after`` is the seconds until the count starts
    again (#876)."""

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _not_for_ai(session: Session, tx: Transaction) -> str | None:
    from purser import matching

    return (
        "the bank row is waiting for the other side of a scheduled transfer"
        if matching.scheduled_transfer_holds(session, only=[tx.id])
        else _not_categorizable(session, tx)
    )


def _not_categorizable(session: Session, tx: Transaction) -> str | None:
    """Why ``tx`` cannot be given a category by ``ask`` or
    ``set_categories``, or None when it can: a live row with one real leg
    and one category leg, on an open account. Everything else has no single
    category to change, or is not the row that is current."""
    from purser import due_entries
    from purser import ledger as ledger_service
    from purser.feed import trueup

    if tx.status not in ("pending", "posted"):
        return f"the transaction is {tx.status}: only pending and posted transactions apply"
    if tx.id in due_entries.waiting_for_bank(session, [tx]):
        return "the entry is waiting for its bank row; edit the entry's category directly"
    replaced = session.execute(
        select(Transaction.id).where(Transaction.reverses_id == tx.id).limit(1)
    ).first()
    if tx.superseded_by is not None or replaced is not None:
        return "a later row replaced this one: use the transaction as it is now"
    if tx.split_account_id is not None:
        return "a split: change its lines instead"
    if voids.voided_ids(session, [tx.id]):
        return "voided: it counts zero (restore it first to change its category)"
    real = [p for p in tx.postings if not p.account.is_virtual]
    virtual = [p for p in tx.postings if p.account.is_virtual]
    if any(p.account.closed_at is not None for p in real):
        return "its account is closed"
    if trueup.true_up_ids(session, [tx.id]):
        return "a balance adjustment Purser posted, not spending or income"
    if ledger_service.is_starting_balance(tx.postings):
        return "the account's starting balance, not spending or income"
    if ledger_service.is_securities_trade(tx.postings):
        return "a securities trade, not spending or income"
    if ledger_service.is_value_change(tx.postings):
        return "a change in an asset's value, not spending or income"
    if not virtual and len(real) > 1:
        return "a transfer between your accounts: it has no category"
    if len(real) != 1 or len(virtual) != 1 or not ledger_service.is_category(virtual[0].account):
        return "not a transaction with one account and one category"
    return None


def _seconds_to_reset() -> int:
    """Seconds until the next midnight of the ledger day."""
    reset = datetime.fromisoformat(resets_at())
    return max(1, int((reset - clock.ledger_now()).total_seconds()))


def _refuse_over_limit(session: Session, limit: int, wanted: int) -> None:
    """Refuse an ask by an API token that can send nothing today (#876)."""
    if limit == 0:
        raise LedgerError(
            f"ai_daily_limit is 0, so Purser sends no transaction to the AI provider when an "
            f"API token asks: none of these {wanted} were sent. A person signed in to the web "
            "app can still ask; to let a token ask, raise the daily limit in Settings -> "
            "Categories -> AI categorization (PUT /config, ai_daily_limit)."
        )
    if asked_today(session) >= limit:
        raise AskLimitReached(
            f"today's limit of {limit} transactions sent to the AI provider (ai_daily_limit, "
            "shared by automatic categorization and asks by an API token) is reached: none of "
            f"these {wanted} were sent. The count starts again at {resets_at()}.",
            retry_after=_seconds_to_reset(),
        )


def ask(
    session: Session,
    *,
    transaction_ids: Sequence[uuid.UUID | str],
    dry_run: bool = False,
    token: ApiToken | None,
    limited: bool,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Ask the model to categorize the chosen transactions, whether or not
    they have a category (decision 161). The one service function behind
    ``POST /categorize/ask`` and MCP ``recategorize_with_ai``.

    The model is asked directly: rules and payee memory are not consulted,
    because the caller asked for the model's answer. The answer meets the
    same bars and refusals as the automatic pass (``_judge``) and is applied
    through the same paths (``_apply_category``), with ``requested`` added to
    its provenance. ``dry_run`` asks and answers and changes no category;
    each answer is still recorded, marked a dry run (#876).

    ``limited`` (an API token asked: REST with a token, every MCP call): the
    rows sent count toward ``ai_daily_limit`` with the automatic pass's,
    dry runs included. The day's count is read before each request, with no
    lock, so senders running at once may pass the limit by the requests
    they have in flight. A call is refused before it sends anything when
    the limit is 0 (``LedgerError``) or already reached
    (``AskLimitReached``); a call that reaches it part-way answers the rest
    ``not_asked``, and its answer's ``limit`` says how many were left out
    and when the count starts again. A person signed in to the web app is
    not limited and not counted (decision 161).

    Each row answers with one outcome: ``changed``, ``unchanged`` (the model
    chose the category the row has), ``transfer`` (the category stays as it
    was), ``below_confidence``, ``no_answer``,
    ``refused`` (an answer the row cannot take, or a row that changed while
    the model answered), ``skipped`` (never sent: ``_not_categorizable``) or
    ``not_asked`` (the provider failed first). A provider failure ends the
    asking: the rows already handled keep their outcomes and the rest are
    ``not_asked``.

    It commits: before each provider request, so no transaction is open
    while the provider answers, and after writing each answer, which is
    applied and recorded in a transaction of its own (#872).
    """
    from purser import transaction_identity

    settings = appsettings.effective()
    if settings.ai_provider == "none":
        raise LedgerError(
            "AI categorization is off: no provider is configured. Choose one in Settings -> "
            "Categories -> AI categorization (PUT /config, ai_provider), then ask again."
        )
    if not settings.ai_model:
        raise LedgerError(
            "AI categorization has a provider but no model. Choose a model in Settings -> "
            "Categories -> AI categorization (PUT /config, ai_model), then ask again."
        )
    refs = list(dict.fromkeys(str(ref).strip() for ref in transaction_ids))
    resolved = transaction_identity.supplied_refs(session, refs)
    refs = list(dict.fromkeys(resolved.get(ref, ref) for ref in refs))
    if not refs:
        raise LedgerError("name at least one transaction to ask about")
    if len(refs) > MAX_ASK_TRANSACTIONS:
        raise LedgerError(
            f"at most {MAX_ASK_TRANSACTIONS} transactions a call; this call names {len(refs)}"
        )
    limit = int(settings.ai_daily_limit) if limited else None
    if limit is not None:
        _refuse_over_limit(session, limit, len(refs))
    actor_token_id = token.id if token else None
    offer: _Offer | None = None
    provider_error: str | None = None
    asked: list[str] = []
    left_out = 0
    reached = False
    results: list[dict[str, Any]] = []

    def answer(ref: str, outcome: str, **fields: Any) -> None:
        results.append({"transaction_id": ref, "outcome": outcome, **fields})

    for ref in refs:
        if provider_error is not None:
            answer(ref, RESULT_NOT_ASKED, reason="the provider failed before this one was sent")
            continue
        try:
            tx_id = uuid.UUID(ref)
        except ValueError:
            answer(ref, RESULT_SKIPPED, reason="not a transaction id")
            continue
        tx = _load_row(session, tx_id)
        if tx is None:
            answer(ref, RESULT_SKIPPED, reason="no transaction has this id")
            continue
        reason = _not_for_ai(session, tx)
        if reason is not None:
            answer(ref, RESULT_SKIPPED, reason=reason)
            continue
        if limit is not None and not reached:
            reached = asked_today(session) >= limit
        if reached:
            left_out += 1
            answer(ref, RESULT_NOT_ASKED, reason=OVER_LIMIT)
            continue
        if offer is None:
            offer = _load_offer(session)
        question = _question(tx)
        # End the transaction before the request (#872): held open, it
        # would hold back every events/poll and webhook delivery until
        # the provider answered, up to 100 times over in one call.
        session.commit()
        try:
            suggestion = _suggest(settings, question, offer, client)
        except ai_providers.AiProviderError as exc:
            provider_error = str(exc)
            log.warning("categorize.provider_error", error=provider_error, trigger=TRIGGER_REQUEST)
            answer(ref, RESULT_NOT_ASKED, reason=f"the provider failed: {provider_error}")
            continue
        outcome, fields = _answer_request(
            session,
            settings,
            tx,
            question,
            suggestion,
            dry_run=dry_run,
            counted=limit is not None,
            actor_token_id=actor_token_id,
            token=token,
        )
        asked.append(ref)
        answer(ref, outcome, **fields)
    counts = _counts(results)
    out: dict[str, Any] = {
        "provider": settings.ai_provider,
        "model": str(settings.ai_model),
        "dry_run": dry_run,
        "asked": len(asked),
        "counts": counts,
        "provider_error": provider_error,
        "results": results,
    }
    if limit is not None:
        out["limit"] = {
            "daily_limit": limit,
            "remaining_today": max(0, limit - asked_today(session)),
            "left_out": left_out,
            "resets_at": resets_at(),
        }
    return out


def _counts(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {key: 0 for key in RESULT_OUTCOMES}
    for row in results:
        counts[row["outcome"]] += 1
    return counts


def _answer_request(
    session: Session,
    settings: Settings,
    tx: Transaction,
    question: _Question,
    suggestion: ai_providers.Suggestion | None,
    *,
    dry_run: bool,
    counted: bool,
    actor_token_id: uuid.UUID | None,
    token: ApiToken | None,
) -> tuple[str, dict[str, Any]]:
    """What ``ask`` does with one provider answer: its outcome and the
    result's fields. Lock the row and apply a category only if it still reads
    as it was sent and this is a live run. Record the ask and commit."""
    from purser import ledger as ledger_service

    current = question.category
    transfer = suggestion is not None and suggestion.category_path == ASK_TRANSFER
    record = True
    changed: str | None = None
    try:
        # This transaction holds nothing yet, so it may wait for a row a
        # person is writing: rows first, the balance watermark after.
        ledger_service.lock_rows(session, [tx])
    except ledger_service.RowChanged as exc:
        # Removed while the provider answered: nothing to record against.
        changed, record = str(exc), False
    else:
        now = _load_row(session, tx.id)
        assert now is not None  # locked
        if transfer:
            current = _question(now).category
        elif _not_for_ai(session, now) is not None or _question(now) != question:
            changed = "the transaction changed while the model was answering: ask again"
        tx = now
    if suggestion is None:
        outcome, result = ASK_NO_ANSWER, ASK_NO_ANSWER
        fields: dict[str, Any] = {"category": current}
    elif changed is not None:
        outcome, result = ASK_REFUSED, ASK_REFUSED
        fields = {
            "category": current,
            "suggested_category": suggestion.category_path,
            "confidence": suggestion.confidence,
            "reason": changed,
        }
    elif transfer:
        outcome = result = ASK_TRANSFER
        fields = {
            "category": current,
            "suggested_category": suggestion.category_path,
            "confidence": suggestion.confidence,
        }
    elif suggestion.category_path == current:
        outcome, result = ASK_UNCHANGED, ASK_UNCHANGED
        fields = {"category": current, "confidence": suggestion.confidence}
    else:
        verdict = _judge(session, settings, tx, suggestion)
        outcome = verdict.outcome
        said = {"suggested_category": suggestion.category_path}
        said_confidence = {"confidence": suggestion.confidence}
        current_id = tx.id
        refusal = verdict.reason
        if verdict.category is not None and not dry_run:
            try:
                # A savepoint: a row that refuses the write (another writer
                # changed something it depends on) loses only its own
                # changes, and the ask is still recorded.
                with session.begin_nested():
                    current_id = _apply_category(
                        session,
                        tx,
                        verdict.category.id,
                        provenance=_provenance(settings, suggestion, requested=True),
                        actor_token_id=actor_token_id,
                        token=token,
                    ).id
            except LedgerError as exc:
                outcome, refusal = ASK_REFUSED, str(exc)
        result = outcome
        if outcome == ASK_APPLIED:
            result = RESULT_CHANGED
            fields = {
                "old_category": current,
                "new_category": suggestion.category_path,
                **said_confidence,
            }
            if not dry_run:
                # A posted row is never edited: the category is on its
                # replacement, which is the row to read or change next.
                fields["current_id"] = str(current_id)
        elif outcome == ASK_BELOW_CONFIDENCE:
            fields = {
                "category": current,
                **said,
                **said_confidence,
                "threshold": verdict.threshold,
            }
        else:
            fields = {"category": current, **said, **said_confidence, "reason": refusal}
    if record:
        _record_ask(
            session,
            tx.id,
            settings,
            trigger=TRIGGER_REQUEST,
            outcome=outcome,
            suggestion=suggestion,
            actor_token_id=actor_token_id,
            counted=counted,
            dry_run=dry_run,
        )
    session.commit()
    return result, fields


# ``set_categories`` (#797): a backlog's categories in one call.
MAX_SET_TRANSACTIONS = 500
SET_CHANGED = "changed"
SET_UNCHANGED = "unchanged"
SET_REFUSED = "refused"
SET_RESULTS = (SET_CHANGED, SET_UNCHANGED, SET_REFUSED)


def requested_rows(
    *,
    rows: Sequence[Mapping[str, Any]] | None,
    transaction_ids: Sequence[str] | None,
    category: str | None,
) -> list[tuple[str, str]]:
    """The ``(transaction id, category)`` pairs a request names, in one of
    two forms: ``rows`` of ``{transaction_id, category}``, or
    ``transaction_ids`` that all take ``category``."""
    if (rows is None) == (transaction_ids is None):
        raise LedgerError("send either rows, or transaction_ids with category")
    if rows is not None:
        if category is not None:
            raise LedgerError("category goes with transaction_ids; each row names its own")
        pairs = []
        for row in rows:
            if not row.get("transaction_id") or not row.get("category"):
                raise LedgerError("each row needs transaction_id and category")
            pairs.append((str(row["transaction_id"]), str(row["category"])))
        return pairs
    if not category:
        raise LedgerError("transaction_ids needs category")
    return [(str(tx_id), category) for tx_id in transaction_ids or []]


def set_categories(
    session: Session,
    *,
    rows: Sequence[tuple[str, str]],
    token: ApiToken,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Give each transaction of ``rows`` (``(transaction id, category)``
    pairs, 1 to ``MAX_SET_TRANSACTIONS``) its category, as
    ``ledger.update_transaction`` would one at a time: a pending row changes
    in place, a posted one becomes a reversal plus a replacement, and each
    writes its own audit row. The one service function behind ``POST
    /transactions/categorize`` and MCP ``categorize_transactions`` (#797).

    Each row answers ``changed`` (with ``id``, the row that carries the
    category now; none on a dry run), ``unchanged`` (it already has that
    category) or ``refused`` with the reason: an unknown id or category, a
    transfer target (``[account]`` restructures the row: one at a time with
    update_transaction), a row listed twice, and every row
    ``_not_categorizable`` names (split, transfer, closed account, not the
    current row, voided, Purser's own entries). A row is written in its own
    savepoint, so one refusal never undoes the others.

    Every row is locked before it is checked and stays locked until the
    call commits. ``batch_id`` is the call's audit request id: every audit
    row the call wrote carries it, which ties the batch together; an
    administrator finds them with ``GET /audit?request_id=``. There is no
    undo of a batch as such. ``dry_run`` checks every row through the same
    path and keeps nothing."""
    from purser import balances, transaction_identity
    from purser import ledger as ledger_service
    from purser.core import ledger as core

    if not rows:
        raise LedgerError("name at least one transaction to categorize")
    if len(rows) > MAX_SET_TRANSACTIONS:
        raise LedgerError(
            f"at most {MAX_SET_TRANSACTIONS} transactions a call; this call names {len(rows)}"
        )
    resolved = transaction_identity.supplied_refs(session, [ref for ref, _ in rows])
    targets: dict[str, Account | str] = {}

    def target(ref: str) -> Account | str:
        """The category ``ref`` names, or why it cannot be one."""
        if ref not in targets:
            if core.parse_transfer_target(ref) is not None:
                targets[ref] = (
                    "a transfer target restructures the row: convert it with update_transaction"
                )
            else:
                try:
                    found = ledger_service.resolve_account(session, ref)
                except LedgerError as exc:
                    targets[ref] = str(exc)
                else:
                    targets[ref] = found if found.is_virtual else f"{found.path} is not a category"
        return targets[ref]

    results: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()

    def refuse(ref: str, reason: str) -> None:
        results.append({"transaction_id": ref, "result": SET_REFUSED, "reason": reason})

    def one(ref: str, category_ref: str) -> None:
        try:
            tx_id = uuid.UUID(resolved.get(ref, ref))
        except ValueError:
            refuse(ref, "not a transaction id")
            return
        # The parsed id: one row written two ways (case, braces) is one row.
        if tx_id in seen:
            refuse(ref, "listed more than once in this call")
            return
        seen.add(tx_id)
        category = target(category_ref)
        if isinstance(category, str):
            refuse(ref, category)
            return
        found = session.get(Transaction, tx_id)
        if found is None:
            refuse(ref, "no transaction has this id")
            return
        try:
            # Locked before it is checked, as update_transaction locks it:
            # a change that committed meanwhile is read, not written over.
            ledger_service.lock_rows(session, [found])
        except LedgerError as exc:
            refuse(ref, str(exc))
            return
        tx = session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(Transaction.id == tx_id)
            .execution_options(populate_existing=True)
        ).scalar_one()
        reason = _not_categorizable(session, tx)
        if reason is not None:
            refuse(ref, reason)
            return
        current = next(p.account for p in tx.postings if p.account.is_virtual)
        if current.id == category.id:
            results.append({"transaction_id": ref, "result": SET_UNCHANGED})
            return
        try:
            with session.begin_nested():
                carried = ledger_service.update_transaction(
                    session, tx_id=tx_id, token=token, category_ref=str(category.id)
                )
        except LedgerError as exc:
            refuse(ref, str(exc))
            return
        changed: dict[str, Any] = {
            "transaction_id": ref,
            "result": SET_CHANGED,
            "category": category.path,
        }
        if not dry_run:
            changed["id"] = str(carried.id)
        results.append(changed)

    if dry_run:
        # Written through the same path inside a savepoint that is rolled
        # back: it marks no balances (no watermark lock, no recompute).
        with balances.suspend_marks(session):
            outer = session.begin_nested()
            try:
                for raw_ref, category_ref in rows:
                    one(str(raw_ref).strip(), str(category_ref).strip())
            finally:
                outer.rollback()
    else:
        # Each row's savepoint commit would recompute the stored running
        # balances from its date on; the marks are held and made once.
        with balances.defer_marks(session):
            for raw_ref, category_ref in rows:
                one(str(raw_ref).strip(), str(category_ref).strip())
    counts = {key: sum(r["result"] == key for r in results) for key in SET_RESULTS}
    request_id = audit.current_request_id.get()
    return {
        "dry_run": dry_run,
        "batch_id": str(request_id) if request_id is not None and not dry_run else None,
        "counts": counts,
        "results": results,
    }
