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
to have the model look at rows they choose, categorized or not.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import ColumnElement, cast, exists, func, literal, select, text
from sqlalchemy.orm import Session, aliased, selectinload

from purser import ai_providers, appsettings, audit, clock, lineage, voids
from purser import rules as rules_service
from purser.config import Settings
from purser.core import rules as core_rules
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
MIN_DETERMINISTIC_OCCURRENCES = 2

# A bracket answer restructures the row and moves a SECOND account's balance,
# where an ordinary category error is one field and one inline edit. Under
# DESIGN §11 rule 5 a bracket conversion may also be reconciled against a live
# counterpart — and a merge is balance-neutral, so §7.3's drift check cannot
# detect a bad one. This bar is what stands in for that missing check, so it
# is deliberately well above the 0.5 default `_parse_reply` assigns when a
# model omits the field. Below it the row stays uncategorized and surfaces
# for review (DESIGN §4). The operator's `ai_min_confidence` raises it, never
# lowers it: a bracket answer needs max(this, ai_min_confidence).
BRACKET_MIN_CONFIDENCE = 0.85

# What sent a row to the model (ai_category_asks.trigger, decision 161): the
# automatic pass, which ``ai_daily_limit`` bounds, or a request for chosen
# rows (``ask``), which it does not.
TRIGGER_AUTO = "auto"
TRIGGER_REQUEST = "request"
# ai_category_asks.outcome: what became of one provider answer.
ASK_APPLIED = "applied"
ASK_UNCHANGED = "unchanged"
ASK_BELOW_CONFIDENCE = "below_confidence"
ASK_NO_ANSWER = "no_answer"
ASK_REFUSED = "refused"
# The most rows one ``ask`` call takes: each is one provider request inside
# the call, so the bound is what keeps a call's duration and cost in sight.
MAX_ASK_TRANSACTIONS = 100
# pg_try_advisory_xact_lock(AI_ASK_LOCK, 0): one automatic pass at a time
# reads the day's count and asks the model, so two passes that overlap (the
# post-sync pass and POST /categorize/run) cannot both spend the same budget.
# The pass that does not get it asks nothing and reports its rows deferred.
AI_ASK_LOCK = 1347773015


def not_balance_adjustment() -> ColumnElement[bool]:
    """SQL: ``accounts.path`` is outside the balance-adjustments subtree
    (#983), which payee memory never learns and the AI is never offered
    (#1006)."""
    return ~Account.path.op("<@")(cast(literal(BALANCE_ADJUSTMENTS_PATH), LtreeType()))


def payee_memory(session: Session, payee_id: uuid.UUID) -> uuid.UUID | None:
    """The category this payee's accepted history points to: the most common
    non-uncategorized category leg across posted transactions, each counted
    once as it stands now (chain heads, voided rows left out). Posted only —
    pending rows may carry AI suggestions nobody has confirmed."""
    rows = session.execute(
        select(Posting.account_id, func.count().label("n"))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            # Aggregate across the alias group (#174): a retroactive rename
            # points several raw payees at one friendly payee, and memory must
            # count all of them or consolidation buys nothing.
            Transaction.payee_id.in_(rules_service.alias_group(session, payee_id)),
            Transaction.status == "posted",
            # One count per row as it stands: a correction's original and
            # its reversal are history, not two more votes for a category,
            # and a void's zero row and the row it voided count nothing
            # (decision 174).
            lineage.chain_head_clause(),
            ~voids.voided_clause(),
            Account.is_virtual.is_(True),
            # Categories only: a trade's cash leg on a system account
            # (equity.securities, decision 103) is not what a payee is spent on.
            Account.type.in_(CATEGORY_TYPES),
            Account.path.not_in(UNCATEGORIZED_PATHS),
            # A balance adjustment (#983) is how a line was booked, not
            # what the payee is: learnt from two adjustment lines of one
            # lender, a later fee of that payee would be born outside
            # spending and never asked about (#1006).
            not_balance_adjustment(),
        )
        .group_by(Posting.account_id)
        .order_by(func.count().desc())
        .limit(1)
    ).first()
    if rows is None or rows.n < MIN_DETERMINISTIC_OCCURRENCES:
        return None
    account_id: uuid.UUID = rows.account_id
    return account_id


def _uncategorized_conditions() -> tuple[ColumnElement[bool], ...]:
    """SQL: the enclosing query's ``transactions`` row is one the pass may
    categorize. Uncategorized pending AND posted rows, chain heads only (a
    corrected row is never corrected twice, and its replacement carries the
    category). Split rows are left out (decision 87): they are read-only,
    and a category leg of one is not the row's category. So are rows on a
    closed account: it is read-only, and its posted rows cannot take a
    reversal+replacement correction (DESIGN §3.4). One predicate for the
    pass and for the counts ``status`` reports."""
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
            .where(*_uncategorized_conditions())
            .order_by(Transaction.date.desc(), Transaction.created_at.desc(), Transaction.id.desc())
        ).scalars()
    )


def _asked(settings: Settings) -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row has an answer on
    record from the current provider and model (decision 161)."""
    return exists().where(
        AiCategoryAsk.transaction_id == Transaction.id,
        AiCategoryAsk.provider == settings.ai_provider,
        AiCategoryAsk.model == (settings.ai_model or ""),
    )


def asked_today(session: Session) -> int:
    """How many rows the automatic pass has sent to the provider this ledger
    day: the count ``ai_daily_limit`` is held against (decision 161)."""
    return int(
        session.execute(
            select(func.count(AiCategoryAsk.id)).where(
                AiCategoryAsk.trigger == TRIGGER_AUTO,
                AiCategoryAsk.ledger_day == clock.ledger_today(),
            )
        ).scalar_one()
    )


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
    conditions = _uncategorized_conditions()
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
    target) is an answer for this row: it fits the row's currency, and a
    real account would not make a transfer of a pair a person said is not a
    transfer (``transfers.machine_answer_refused``, #386 review). Either way
    the answer counts as none, and the next tier tries."""
    from purser import transfers  # function-local, as in _apply_category

    return (
        fits_currency(session, tx, category_id)
        and fits_securities_target(session, tx, category_id)
        and not transfers.machine_answer_refused(session, tx, category_id, pairs=pairs)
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


# What ``_try_apply_outcome`` did with a row.
_ROW_APPLIED = "applied"
_ROW_BUSY = "busy"  # another writer held it: nothing was decided about the row
_ROW_SKIPPED = "skipped"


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
    """Whether ``_try_apply_outcome`` applied the category."""
    return (
        _try_apply_outcome(
            session,
            tx,
            category_id,
            provenance=provenance,
            actor_token_id=actor_token_id,
            token=token,
            pairs=pairs,
        )
        == _ROW_APPLIED
    )


def _try_apply_outcome(
    session: Session,
    tx: Transaction,
    category_id: uuid.UUID,
    *,
    provenance: dict[str, Any],
    actor_token_id: uuid.UUID | None,
    token: ApiToken | None,
    pairs: "SuppressedPairs | None" = None,
) -> str:
    """``_apply_category`` for the pass, which goes on past a row that
    changed under it (#386 review): a concurrent merge or correction took it
    (``ledger.RowChanged``, seen under the row lock before anything is
    written), or an '[account]' answer turned into one that would undo "not
    a transfer" after the pre-check (``transfers.MachineAnswerRefused``), or
    the row or the '[account]' conversion's other row is one another writer
    holds — a person matching it, a sale linking it (``ledger.RowBusy``,
    decision 103): the row stays as it is for the next pass. Returns
    ``_ROW_APPLIED``, ``_ROW_BUSY`` (only held: the AI tier records nothing then, so
    the row is asked again, #824 round 6) or ``_ROW_SKIPPED``."""
    from purser import ledger as ledger_service
    from purser import transfers as transfers_service

    try:
        # The pass holds the balance watermark after its first write, so it
        # never waits for a row (the lock order in ``matching``, #824 round
        # 5): a row a person is deciding a match on — whose hand-entry
        # category write will need the watermark — is skipped for the next
        # pass instead of closing a deadlock.
        ledger_service.lock_rows(session, [tx], skip_locked=True)
        _apply_category(
            session,
            tx,
            category_id,
            provenance=provenance,
            actor_token_id=actor_token_id,
            token=token,
            pairs=pairs,
        )
    except ledger_service.RowBusy as exc:
        log.info("categorize.row_skipped", transaction_id=str(tx.id), reason=str(exc))
        return _ROW_BUSY
    except (ledger_service.RowChanged, transfers_service.MachineAnswerRefused) as exc:
        log.info("categorize.row_skipped", transaction_id=str(tx.id), reason=str(exc))
        return _ROW_SKIPPED
    return _ROW_APPLIED


@dataclass
class _Offer:
    """What the model may answer with, loaded once per pass or call: the
    category tree, plus real accounts as ``[path]``."""

    paths: list[str]
    descriptions: dict[str, str]

    def for_row(self, real_leg: Posting | None) -> list[str]:
        """The list for one row: a transfer to the row's own account is not
        legal, so its bracket entry is left out."""
        own = f"[{real_leg.account.path}]" if real_leg else None
        return [path for path in self.paths if path != own]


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
    # Real accounts as `[path]` — the transfer sugar (DESIGN §3.3).
    # Without these a transfer row has NO correct answer available:
    # §3.2 deliberately omits transfer categories because the category
    # FIELD handles them, and this list was virtual-only (issue #183).
    # Hidden and closed accounts are excluded; the row's own account is
    # filtered per row (``_Offer.for_row``).
    transfer_targets = list(
        session.execute(
            select(Account).where(
                Account.is_virtual.is_(False),
                Account.hidden_at.is_(None),
                Account.closed_at.is_(None),
            )
        ).scalars()
    )
    paths.extend(f"[{a.path}]" for a in transfer_targets)
    for a in transfer_targets:
        descriptions[f"[{a.path}]"] = (
            f"transfer to/from the {a.name} account — use when this row "
            "moves money between the user's own accounts"
        )
    return _Offer(paths=paths, descriptions=descriptions)


def _suggest(
    settings: Settings, tx: Transaction, offer: _Offer, client: httpx.Client | None
) -> ai_providers.Suggestion | None:
    """One provider request about one row. None: the reply was unparseable
    or outside the offered list. Raises AiProviderError when the provider
    gave no answer at all."""
    real_leg = next((p for p in tx.postings if not p.account.is_virtual), None)
    return ai_providers.suggest(
        settings,
        payee=tx.payee.name if tx.payee else None,
        description=tx.description,
        amount=Decimal(real_leg.amount) if real_leg else Decimal(0),
        categories=offer.for_row(real_leg),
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
    pairs: "SuppressedPairs",
) -> _Verdict:
    """The bars and refusals every model answer meets, whoever asked
    (§11.1): the confidence floor, the higher bar of a bracket answer, the
    row's currency, and the "not a transfer" memory."""
    from purser import transfers as transfers_service

    is_bracket = suggestion.category_path.startswith("[")
    floor = float(settings.ai_min_confidence)
    if is_bracket and suggestion.confidence < max(BRACKET_MIN_CONFIDENCE, floor):
        # Leave it uncategorized rather than restructure the row and move
        # a second account's balance on a low-confidence guess (§11.1).
        log.info(
            "categorize.bracket_below_threshold",
            transaction_id=str(tx.id),
            target=suggestion.category_path,
            confidence=suggestion.confidence,
            threshold=max(BRACKET_MIN_CONFIDENCE, floor),
        )
        return _Verdict(ASK_BELOW_CONFIDENCE, threshold=max(BRACKET_MIN_CONFIDENCE, floor))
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
    category = session.execute(
        select(Account).where(Account.path == suggestion.category_path.strip("[]"))
    ).scalar_one()
    if not fits_currency(session, tx, category.id):
        log.info(
            "categorize.currency_mismatch",
            transaction_id=str(tx.id),
            target=suggestion.category_path,
        )
        return _Verdict(
            ASK_REFUSED, reason="the answer's currency is not the transaction's currency"
        )
    if transfers_service.machine_answer_refused(session, tx, category.id, pairs=pairs):
        log.info(
            "categorize.not_a_transfer",
            transaction_id=str(tx.id),
            target=suggestion.category_path,
        )
        return _Verdict(
            ASK_REFUSED,
            reason="the only matching row in that account is one you said is not a transfer",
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
) -> None:
    """One provider answer on record (decision 161), against the row that
    was asked. Never called for a provider failure: that is not an answer."""
    session.add(
        AiCategoryAsk(
            transaction_id=tx_id,
            ledger_day=clock.ledger_today(),
            provider=settings.ai_provider,
            model=str(settings.ai_model),
            trigger=trigger,
            outcome=outcome,
            suggested_path=suggestion.category_path if suggestion else None,
            confidence=suggestion.confidence if suggestion else None,
        )
    )


@dataclass
class _AutoBudget:
    """What the automatic pass may still send today, and the rows it must
    not send again (decision 161)."""

    remaining: int
    # Rows with an answer on record from the current provider and model.
    asked: set[uuid.UUID]
    outcomes: dict[str, int] = field(default_factory=dict)

    def spend(self, outcome: str) -> None:
        self.remaining -= 1
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1


def _open_budget(session: Session, settings: Settings) -> _AutoBudget:
    """Read the day's budget for this pass, under the lock that keeps two
    overlapping passes from both spending it. The lock lasts until the
    pass's transaction ends, which is also when its asks become visible to
    the next pass. A pass that does not get the lock asks nothing."""
    locked = bool(
        session.execute(
            text("SELECT pg_try_advisory_xact_lock(:ns, 0)"), {"ns": AI_ASK_LOCK}
        ).scalar_one()
    )
    asked = set(
        session.execute(
            select(AiCategoryAsk.transaction_id)
            .join(Transaction, Transaction.id == AiCategoryAsk.transaction_id)
            .where(
                AiCategoryAsk.provider == settings.ai_provider,
                AiCategoryAsk.model == str(settings.ai_model),
                *_uncategorized_conditions(),
            )
        ).scalars()
    )
    if not locked:
        log.info("categorize.pass_busy")
        return _AutoBudget(remaining=0, asked=asked)
    remaining = max(0, int(settings.ai_daily_limit) - asked_today(session))
    return _AutoBudget(remaining=remaining, asked=asked)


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
    uncategorized for a later day, as does a row another writer held when
    its answer would have been applied (nothing recorded or spent, #824
    round 6). Rules and payee memory are not limited.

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
    for tx in _uncategorized_rows(session):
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

        if tx.payee_id is not None:
            remembered = payee_memory(session, tx.payee_id)
            if remembered is not None and fits(session, tx, remembered, pairs=pairs):
                applied = _try_apply(
                    session,
                    tx,
                    remembered,
                    provenance={"source": "deterministic"},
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
        if not offer.paths:
            stats["unresolved"] += 1
            continue
        if budget is None:
            budget = _open_budget(session, settings)
        if tx.id in budget.asked:
            # This provider and model already answered about this row, and
            # it is still uncategorized: asking again buys the same answer.
            stats["unresolved"] += 1
            continue
        if budget.remaining <= 0:
            stats["deferred"] += 1
            continue
        try:
            suggestion = _suggest(settings, tx, offer, client)
        except ai_providers.AiProviderError as exc:
            provider_down = True
            stats["unresolved"] += 1
            log.warning("categorize.provider_error", error=str(exc))
            continue
        tx_id = tx.id
        if suggestion is None:
            outcome = ASK_NO_ANSWER
        else:
            verdict = _judge(session, settings, tx, suggestion, pairs)
            outcome = verdict.outcome
            if verdict.category is not None:
                row_result = _try_apply_outcome(
                    session,
                    tx,
                    verdict.category.id,
                    provenance=_provenance(settings, suggestion, requested=False),
                    actor_token_id=actor_token_id,
                    token=token,
                    pairs=pairs,
                )
                if row_result == _ROW_BUSY:
                    # Only busy (a person deciding a match on it, say): no
                    # answer was refused, so nothing is recorded or spent and
                    # the next pass asks again (#824 round 6).
                    stats["deferred"] += 1
                    continue
                if row_result == _ROW_SKIPPED:
                    outcome = ASK_REFUSED
        _record_ask(
            session, tx_id, settings, trigger=TRIGGER_AUTO, outcome=outcome, suggestion=suggestion
        )
        budget.spend(outcome)
        stats["ai" if outcome == ASK_APPLIED else "unresolved"] += 1
    if budget is not None and budget.outcomes:
        # The asks are a write of their own (the day's count, the memory of
        # what was asked), whether or not an answer was applied: one audit
        # row for the pass. Each applied answer has its own
        # transaction.categorize row with the provenance.
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="categorize.ask",
            entity_type="categorize",
            after={
                "trigger": TRIGGER_AUTO,
                "provider": settings.ai_provider,
                "model": str(settings.ai_model),
                "asked": sum(budget.outcomes.values()),
                "outcomes": dict(sorted(budget.outcomes.items())),
                "deferred": stats["deferred"],
                "daily_limit": int(settings.ai_daily_limit),
            },
        )
    return stats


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
    RESULT_SKIPPED,
    RESULT_NOT_ASKED,
)


def _not_askable(session: Session, tx: Transaction) -> str | None:
    """Why the model cannot be asked to categorize ``tx``, or None when it
    can: a live row with one real leg and one category leg, on an open
    account. Everything else has no single category to change, or is not
    the row that is current."""
    from purser import ledger as ledger_service
    from purser.feed import trueup

    if tx.status not in ("pending", "posted"):
        return f"the transaction is {tx.status}: only pending and posted transactions apply"
    replaced = session.execute(
        select(Transaction.id).where(Transaction.reverses_id == tx.id).limit(1)
    ).first()
    if tx.superseded_by is not None or replaced is not None:
        return "a later row replaced this one: ask about the transaction as it is now"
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


def ask(
    session: Session,
    *,
    transaction_ids: Sequence[uuid.UUID | str],
    dry_run: bool = False,
    token: ApiToken | None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Ask the model to categorize the chosen transactions, whether or not
    they have a category (decision 161). The one service function behind
    ``POST /categorize/ask`` and MCP ``recategorize_with_ai``.

    The model is asked directly: rules and payee memory are not consulted,
    because the caller asked for the model's answer. The answer meets the
    same bars and refusals as the automatic pass (``_judge``) and is applied
    through the same paths (``_apply_category``), with ``requested`` added to
    its provenance. ``ai_daily_limit`` does not apply. ``dry_run`` asks and
    answers and writes nothing, not even the ask record.

    Each row answers with one outcome: ``changed``, ``unchanged`` (the model
    chose the category the row has), ``below_confidence``, ``no_answer``,
    ``refused`` (an answer the row cannot take), ``skipped`` (never sent:
    ``_not_askable``) or ``not_asked`` (the provider failed first). A
    provider failure ends the asking: the rows already handled keep their
    outcomes and the rest are ``not_asked``.
    """
    from purser import transfers as transfers_service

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
    if not refs:
        raise LedgerError("name at least one transaction to ask about")
    if len(refs) > MAX_ASK_TRANSACTIONS:
        raise LedgerError(
            f"at most {MAX_ASK_TRANSACTIONS} transactions a call; this call names {len(refs)}"
        )
    actor_token_id = token.id if token else None
    pairs = transfers_service.SuppressedPairs()
    offer: _Offer | None = None
    provider_error: str | None = None
    asked: list[str] = []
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
        tx = session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id == tx_id)
        ).scalar_one_or_none()
        if tx is None:
            answer(ref, RESULT_SKIPPED, reason="no transaction has this id")
            continue
        reason = _not_askable(session, tx)
        if reason is not None:
            answer(ref, RESULT_SKIPPED, reason=reason)
            continue
        current = next(p.account.path for p in tx.postings if p.account.is_virtual)
        if offer is None:
            offer = _load_offer(session)
        try:
            suggestion = _suggest(settings, tx, offer, client)
        except ai_providers.AiProviderError as exc:
            provider_error = str(exc)
            log.warning("categorize.provider_error", error=provider_error, trigger=TRIGGER_REQUEST)
            answer(ref, RESULT_NOT_ASKED, reason=f"the provider failed: {provider_error}")
            continue
        asked.append(ref)
        if suggestion is None:
            outcome = ASK_NO_ANSWER
            answer(ref, outcome, category=current)
        elif suggestion.category_path == current:
            outcome = ASK_UNCHANGED
            answer(ref, outcome, category=current, confidence=suggestion.confidence)
        else:
            verdict = _judge(session, settings, tx, suggestion, pairs)
            outcome = verdict.outcome
            said = {"suggested_category": suggestion.category_path}
            said_confidence = {"confidence": suggestion.confidence}
            current_id = tx.id
            refusal = verdict.reason
            if verdict.category is not None and not dry_run:
                try:
                    # A savepoint: a row that refuses the write (it changed
                    # since it was read, another writer holds it) loses only
                    # its own changes, and the call goes on.
                    with session.begin_nested():
                        current_id = _apply_category(
                            session,
                            tx,
                            verdict.category.id,
                            provenance=_provenance(settings, suggestion, requested=True),
                            actor_token_id=actor_token_id,
                            token=token,
                            pairs=pairs,
                        ).id
                except LedgerError as exc:
                    outcome, refusal = ASK_REFUSED, str(exc)
            if outcome == ASK_APPLIED:
                changed: dict[str, Any] = {
                    "old_category": current,
                    "new_category": suggestion.category_path,
                    **said_confidence,
                }
                if not dry_run:
                    # A posted row is never edited: the category is on its
                    # replacement, which is the row to read or change next.
                    changed["current_id"] = str(current_id)
                answer(ref, RESULT_CHANGED, **changed)
            elif outcome == ASK_BELOW_CONFIDENCE:
                answer(
                    ref,
                    outcome,
                    category=current,
                    **said,
                    **said_confidence,
                    threshold=verdict.threshold,
                )
            else:
                answer(ref, outcome, category=current, **said, **said_confidence, reason=refusal)
        if not dry_run:
            _record_ask(
                session,
                tx_id,
                settings,
                trigger=TRIGGER_REQUEST,
                outcome=outcome,
                suggestion=suggestion,
            )
    counts = {key: 0 for key in RESULT_OUTCOMES}
    for row in results:
        counts[row["outcome"]] += 1
    if asked and not dry_run:
        # The call's own audit row: what was asked and what came of it. Each
        # applied answer also has its transaction.categorize row.
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="categorize.ask",
            entity_type="categorize",
            after={
                "trigger": TRIGGER_REQUEST,
                "provider": settings.ai_provider,
                "model": str(settings.ai_model),
                "asked": len(asked),
                "outcomes": {key: n for key, n in counts.items() if n},
                "transaction_ids": asked,
            },
        )
    return {
        "provider": settings.ai_provider,
        "model": str(settings.ai_model),
        "dry_run": dry_run,
        "asked": len(asked),
        "counts": counts,
        "provider_error": provider_error,
        "results": results,
    }
