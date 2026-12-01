"""Brokerage balance true-up after a sync (issue #591, DESIGN §7.4, decision 119).

A brokerage account whose holdings come from the feed is reported as its
postings (its cash) plus its holdings' market value (decision 50). The broker
reports the account's whole balance beside those holdings, so its cash is
``reported balance - holdings value``. When the feed sends a deposit without
the matching buy row (or a buy without its deposit), the postings keep cash
that already became shares, and the account reads above (or below) the
broker's balance by exactly that amount.

After each sync, for each open brokerage account with ``holdings_source =
'feed'`` and ``balance_true_up`` on, whose balance and holdings came in the
SAME fetch, Purser posts ONE system transaction for the difference between
that cash and the account's postings (pending included, dated on or before
the balance date), against ``equity.securities``: cash that moved into or out
of the account's holdings, neither spending nor income. ``origin =
'system'``, payee "Balance adjustment", dated the balance date; a
``brokerage_true_ups`` row names the fetch (UNIQUE per account and fetch), the
register labels it, it is audited (``account.balance_true_up``) and evented
(``account.balance_adjusted``).

It never fires on data it cannot trust (each skip is recorded with its
reason on the sync's audit row): no balance or no balance date; a balance
date after the holdings' date or older than ``feed_stale_days`` before it;
holdings missing from the payload, partial or unpriced, or a stored set for
the fetch's date that does not say what the fetch reports (decision 88 keeps
the day's first set; a later fetch adjusts while its holdings still match
it, decision 130); a closed account, hand-tracked holdings or
the switch off; another currency than ``equity.securities``'; or a fetch
that already adjusted the account. Like the drift check, a failure never
fails the sync: each account runs in its own savepoint.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, events, ledger, locks, reconciliation, voids
from purser.core import ledger as core
from purser.feed import drift, envelope
from purser.feed.providers import plaid as plaid_provider
from purser.holdings import overlay
from purser.models import Account, BrokerageTrueUp, Connection, RawFetch, Suggestion

log = structlog.get_logger()

PAYEE = "Balance adjustment"
DESCRIPTION = "Invested cash: the broker's balance less its holdings"
# The smallest difference worth an entry: a cent. Sub-cent gaps are rounding
# between a fund's unit price and the broker's balance, not missing cash.
THRESHOLD = Decimal("0.01")

ADJUSTED = "adjusted"
IN_STEP = "in_step"
# The set stored for the fetch's date is not what this fetch reports: a
# symbol, a quantity or a value differs (an earlier fetch that day stored
# it), or it holds a hand-tracked row.
HOLDINGS_MISMATCH = "holdings_mismatch"
# A provider that states the account's cash (Plaid's currency positions,
# #688) and a balance less holdings that disagrees with it by a cent or more:
# no adjustment, the difference shown on the account's feed status
# (design amendment 5). ``amount`` is balance-less-holdings minus reported.
CASH_MISMATCH = "cash_mismatch"
# A holding reports fewer vested units than it holds: the reported balance
# may count the unvested ones (decision 107), so the cash is not known.
UNVESTED_HOLDINGS = "unvested_holdings"
# The provider delivered no holdings for the account in this fetch.
HOLDINGS_MISSING = "holdings_missing"
# Open split_backing cards name rows of the account (#627, decision 180):
# attaching them changes the account's cash, so their amount is held back
# from the adjustment (it would post -X now and +X once a card is accepted).
# The rest of a difference is adjusted as usual; when nothing is left, the
# true-up skips with this reason. A rejected card's amount posts at the next
# sync, an accepted one leaves the account in step.
SPLIT_CARD_OPEN = "split_card_open"
# The scales of holdings_snapshots.quantity (NUMERIC(20,6)) and
# market_value (NUMERIC(20,4)).
QUANTITY_PLACES = Decimal("0.000001")
VALUE_PLACES = Decimal("0.0001")


@dataclass(frozen=True)
class Outcome:
    """What the true-up did for one account: ``status`` is ``adjusted``,
    ``in_step`` (nothing to do) or the reason it was skipped."""

    account: Account
    status: str
    amount: Decimal | None = None
    transaction_id: uuid.UUID | None = None
    # What a ``cash_mismatch`` compared: the provider's reported cash and the
    # balance less the holdings, as decimal strings.
    detail: dict[str, str] | None = None
    # The amount held back for open split_backing cards, and how many cards
    # named it (#627): set only when some was held.
    held_for_split_cards: Decimal | None = None
    split_cards: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"account_id": str(self.account.id), "status": self.status}
        if self.amount is not None:
            out["amount"] = str(self.amount)
        if self.transaction_id is not None:
            out["transaction_id"] = str(self.transaction_id)
        if self.detail:
            out.update(self.detail)
        if self.held_for_split_cards is not None:
            out["held_for_split_cards"] = str(self.held_for_split_cards)
            out["split_cards"] = self.split_cards
        return out


def run_after_sync(
    session: Session,
    *,
    connection: Connection,
    payload: dict[str, Any],
    raw_fetch: RawFetch,
    stale_days: int,
) -> list[dict[str, Any]]:
    """True up every mapped feed-holdings brokerage account in ``payload``.
    Returns one entry per brokerage account considered, for the sync's
    audit row. Never raises."""
    results: list[dict[str, Any]] = []
    try:
        ambiguous = envelope.duplicate_account_ids(payload)
        for sf_account in payload.get("accounts", []):
            external_id = sf_account.get("id")
            if external_id is None or external_id in ambiguous:
                continue
            account = session.execute(
                select(Account).where(
                    Account.connection_id == connection.id,
                    Account.external_id == external_id,
                )
            ).scalar_one_or_none()
            if account is None or account.type != "brokerage":
                continue
            try:
                with session.begin_nested():
                    outcome = true_up(
                        session,
                        account=account,
                        sf_account=sf_account,
                        raw_fetch=raw_fetch,
                        stale_days=stale_days,
                    )
            except Exception:
                log.exception("balance true-up failed; sync unaffected", account_id=str(account.id))
                outcome = Outcome(account, "failed")
            results.append(outcome.as_dict())
    except Exception:
        log.exception("balance true-up pass failed; sync unaffected")
    return results


def _same(stored: Decimal | None, reported: Decimal | None, places: Decimal) -> bool:
    """A stored figure equals the fetch's at the column's scale: Postgres
    rounded the reported one (half away from zero) when it was stored."""
    if stored is None or reported is None:
        return stored is None and reported is None
    return Decimal(stored).quantize(places, ROUND_HALF_UP) == reported.quantize(
        places, ROUND_HALF_UP
    )


def _held_value(
    session: Session, account: Account, sf_account: dict[str, Any], raw_fetch: RawFetch
) -> Decimal | str:
    """The holdings value this fetch reported for ``account``, read from the
    snapshot set stored for the fetch's date — or why it cannot be trusted.

    The importer keeps one set per date (decision 88): a later fetch the same
    day adds only the symbols the day's set lacks, so the set may hold an
    earlier fetch's rows (a deploy, a newly mapped account or the switch
    turned on mid-day). It is trusted by what it says, not where it came
    from (decision 130): every row a feed row, the same symbols as this
    fetch, each with this fetch's quantity and value. Then valuing it is
    valuing this fetch's holdings, as every reader values them."""
    from purser.feed.importer import FeedHolding, feed_holding
    from purser.networth import holdings_set_on

    reported = sf_account.get("holdings")
    if not isinstance(reported, list) or not reported:
        return "no_holdings"
    fetched: dict[str, FeedHolding] = {}
    for holding in reported:
        parsed = feed_holding(holding)
        if parsed.symbol in fetched:
            return "partial_holdings"  # a symbol the payload repeats is stored once
        fetched[parsed.symbol] = parsed
    as_of = raw_fetch.fetched_at.date()  # the importer's snapshot date
    rows = holdings_set_on(session, account.id, as_of)
    if (
        len(rows) != len(fetched)
        or any(r.as_of != as_of or r.source != "feed" for r in rows)
        or {r.symbol for r in rows} != fetched.keys()
        or not all(
            _same(r.quantity, fetched[r.symbol].quantity, QUANTITY_PLACES)
            and _same(r.market_value, fetched[r.symbol].market_value, VALUE_PLACES)
            for r in rows
        )
    ):
        return HOLDINGS_MISMATCH
    total = Decimal(0)
    for held in overlay.as_held(session, rows):
        if held.market_value is None:
            if held.quantity is not None and Decimal(held.quantity) == 0:
                continue  # a position the feed lists at zero shares holds nothing
            return "unpriced_holdings"
        total += Decimal(held.market_value)
    return core.quantize(total)


@dataclass(frozen=True)
class Target:
    """The cash a fetch says a feed-holdings brokerage account holds: the
    balance ``reported`` on ``balance_date`` less its holdings' value
    ``holdings_value`` (read from the stored set, decision 130), agreeing
    with the provider's own reported cash where it states one."""

    balance_date: date
    reported: Decimal
    holdings_value: Decimal
    cash: Decimal


def target_cash(
    session: Session,
    *,
    account: Account,
    sf_account: dict[str, Any],
    raw_fetch: RawFetch,
    stale_days: int,
) -> "Target | Outcome":
    """The true-up's target cash from one fetch, or the ``Outcome`` naming
    why the fetch cannot give one (every skip below is a true-up skip
    reason). Shared with the opening cash a Plaid account's history sets
    (#688 slice 2), so both trust exactly the same figures. The caller has
    checked the account itself (open, feed holdings, its currency)."""
    reported = drift._parse_reported(sf_account)
    if reported is None:
        return Outcome(account, "no_balance")
    balance_date = drift.parse_balance_date(sf_account.get("balance-date"))
    if balance_date is None:
        return Outcome(account, "no_balance_date")
    holdings_date: date = raw_fetch.fetched_at.date()
    if balance_date > holdings_date:
        return Outcome(account, "balance_date_mismatch")
    if (holdings_date - balance_date).days > stale_days:
        return Outcome(account, "stale_balance")
    held = _held_value(session, account, sf_account, raw_fetch)
    if isinstance(held, str):
        return Outcome(account, held)

    cash = core.quantize(reported - held)
    stated_cash = sf_account.get(plaid_provider.REPORTED_CASH)
    if sf_account.get(plaid_provider.UNVESTED):
        return Outcome(account, UNVESTED_HOLDINGS)
    if stated_cash is not None:
        # A provider that states the cash (#688): trust the figure only when
        # the balance less the holdings says the same, within the cent
        # (amendment 5).
        stated = core.quantize(Decimal(str(stated_cash)))
        gap = core.quantize(cash - stated)
        if abs(gap) >= THRESHOLD:
            return Outcome(
                account,
                CASH_MISMATCH,
                amount=gap,
                detail={"reported_cash": str(stated), "balance_less_holdings": str(cash)},
            )
    return Target(
        balance_date=balance_date, reported=core.quantize(reported), holdings_value=held, cash=cash
    )


def held_for_split_cards(session: Session, account: Account, as_of: date) -> tuple[Decimal, int]:
    """What open (or snoozed) split_backing cards hold of ``account``'s cash
    on ``as_of``, and how many cards hold it.

    What attaching would take out of the postings is a split LINE's money,
    once, when a row offered for it is that same money. So it is held per
    line: for each split line (on this account) some open card offers rows
    for, and only when the split is dated on or before ``as_of`` (otherwise
    the line is not in the compared postings and nothing is counted twice),
    the smaller of the line's leg on the account and the sum of the distinct
    rows its cards name that count in the postings on ``as_of`` (live, dated
    on or before it, the pending-inclusive basis). Two exact rows offered for
    one line hold the line's amount once; a row dated before the split with
    ``as_of`` between them holds nothing."""
    from purser import lineage, suggestions
    from purser.models import Posting, Transaction

    cards = list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions.KIND_SPLIT_BACKING,
                Suggestion.status == suggestions.STATUS_OPEN,
                Suggestion.subject_account_id == account.id,
            )
        ).scalars()
    )
    if not cards:
        return Decimal(0), 0
    # card -> (split id as drafted, line amount, the rows it names)
    drafted: dict[uuid.UUID, tuple[uuid.UUID, str, Decimal, list[uuid.UUID]]] = {}
    for card in cards:
        draft = card.draft or {}
        try:
            split_id = uuid.UUID(str(draft.get("split_transaction_id")))
            line_amount = Decimal(str(draft.get("line_amount")))
        except (ValueError, ArithmeticError):
            continue
        ids: list[uuid.UUID] = []
        for row in draft.get("rows") or []:
            try:
                ids.append(uuid.UUID(str(row.get("id"))))
            except (ValueError, AttributeError):
                continue
        drafted[card.id] = (split_id, str(draft.get("line_target")), line_amount, ids)
    if not drafted:
        return Decimal(0), 0
    every_row = {i for _, _, _, ids in drafted.values() for i in ids}
    every_split = {split_id for split_id, _, _, _ in drafted.values()}
    current = lineage.current_rows(session, every_row | every_split)
    # An account with a broker-anchored opening cash (#688 slice 2): the
    # hold is what the pending attach would change in the balance on as_of
    # once the opening cash is re-derived. A backing row dated on or before
    # its day B changes nothing (the opening cash takes it back); a row dated
    # after B changes the balance by its amount, whatever the line's date.
    # So only rows dated after B hold, up to the line's amount. A
    # ledger-anchored opening cash is never re-derived: #627's rule applies.
    from purser.feed import opening_cash

    absorbed = opening_cash.get(session, account.id)
    if absorbed is not None and absorbed.anchor != opening_cash.BROKER:
        absorbed = None
    # The live split heads dated on or before as_of: only their lines are in
    # the compared postings.
    in_postings = set(
        session.execute(
            select(Transaction.id).where(
                Transaction.id.in_({current[i] for i in every_split}),
                Transaction.split_account_id.is_not(None),
                Transaction.status.in_([core.Status.POSTED.value, core.Status.PENDING.value]),
                Transaction.superseded_by.is_(None),
                # #627: only a line in the compared postings holds; with a
                # broker-anchored opening cash the line's date does not
                # matter (above).
                *([Transaction.date <= as_of] if absorbed is None else []),
                lineage.chain_head_clause(),
            )
        ).scalars()
    )
    legs = dict(
        session.execute(
            select(Transaction.id, Posting.amount)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.id.in_({current[i] for i in every_row}),
                Posting.account_id == account.id,
                Transaction.status.in_([core.Status.POSTED.value, core.Status.PENDING.value]),
                Transaction.superseded_by.is_(None),
                Transaction.date <= as_of,
                *([Transaction.date > absorbed.balance_date] if absorbed is not None else []),
                lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
        ).all()
    )
    # line (split head, target, amount) -> its cards and the rows they name
    lines: dict[tuple[uuid.UUID, str, Decimal], tuple[set[uuid.UUID], set[uuid.UUID]]] = {}
    for card_id, (split_id, target, line_amount, ids) in drafted.items():
        head = current[split_id]
        if head not in in_postings:
            continue
        key = (head, target, core.quantize(line_amount))
        card_ids, row_ids = lines.setdefault(key, (set(), set()))
        card_ids.add(card_id)
        row_ids.update(current[i] for i in ids if current.get(i) in legs)
    held = Decimal(0)
    holding: set[uuid.UUID] = set()
    for (_, _, line_amount), (card_ids, row_ids) in lines.items():
        leg = -line_amount  # the line's leg on this account
        rows = core.quantize(sum((Decimal(legs[r]) for r in row_ids), Decimal(0)))
        if not leg or not rows or (leg > 0) != (rows > 0):
            continue
        held += leg if abs(leg) <= abs(rows) else rows
        holding |= card_ids
    return core.quantize(held), len(holding)


def true_up(
    session: Session,
    *,
    account: Account,
    sf_account: dict[str, Any],
    raw_fetch: RawFetch,
    stale_days: int,
) -> Outcome:
    """True up one account from one fetch (the caller's savepoint)."""
    if account.closed_at is not None:
        return Outcome(account, "closed")
    if sf_account.get(plaid_provider.HOLDINGS_MISSING):
        # The fetch listed the account without its holdings (#688): its
        # balance, if any, is no reconciled figure.
        return Outcome(account, HOLDINGS_MISSING)
    if account.holdings_source != "feed":
        return Outcome(account, "manual_holdings")
    if not account.balance_true_up:
        return Outcome(account, "off")
    locked = locks.lock_account(session, account.id)
    if locked is None:
        return Outcome(account, "gone")
    account = locked
    securities = ledger.securities_account(session)
    if account.currency.strip() != securities.currency.strip():
        return Outcome(account, "currency")
    already = session.execute(
        select(BrokerageTrueUp.transaction_id).where(
            BrokerageTrueUp.account_id == account.id,
            BrokerageTrueUp.raw_fetch_id == raw_fetch.id,
        )
    ).first()
    if already is not None:
        return Outcome(account, "already_adjusted")

    target = target_cash(
        session, account=account, sf_account=sf_account, raw_fetch=raw_fetch, stale_days=stale_days
    )
    if isinstance(target, Outcome):
        return target
    balance_date, reported, held, cash = (
        target.balance_date,
        target.reported,
        target.holdings_value,
        target.cash,
    )
    postings = reconciliation.ledger_balance(
        session, account.id, balance_date, reconciliation.BASIS_PENDING_INCLUSIVE
    )
    difference = core.quantize(cash - postings)
    # The rows open split_backing cards name count in the postings now and
    # leave them once attached: hold their amount back, adjust the rest.
    held_back, cards_holding = held_for_split_cards(session, account, balance_date)
    if held_back:
        difference = core.quantize(difference + held_back)
    held_kw: dict[str, Any] = (
        {"held_for_split_cards": held_back, "split_cards": cards_holding} if held_back else {}
    )
    if abs(difference) < THRESHOLD:
        return Outcome(account, SPLIT_CARD_OPEN if held_back else IN_STEP, **held_kw)

    tx = ledger.create_flat_transaction(
        session,
        account_ref=str(account.id),
        category_ref=str(securities.id),
        amount=difference,
        date=balance_date,
        payee_name=PAYEE,
        description=DESCRIPTION,
        requested_status=core.Status.POSTED,
        origin=core.Origin.SYSTEM,
        token=None,
        system_leg=True,
    )
    session.add(
        BrokerageTrueUp(
            transaction_id=tx.id,
            account_id=account.id,
            raw_fetch_id=raw_fetch.id,
            balance_date=balance_date,
            reported=core.quantize(reported),
            holdings_value=held,
        )
    )
    session.flush()
    facts: dict[str, Any] = {
        "account_id": str(account.id),
        "as_of": balance_date.isoformat(),
        "amount": str(difference),
        "transaction_id": str(tx.id),
        "reported": str(core.quantize(reported)),
        "holdings_value": str(held),
        "postings_before": str(postings),
        "raw_fetch_id": str(raw_fetch.id),
    }
    if held_back:
        facts["held_for_split_cards"] = str(held_back)
        facts["split_cards"] = cards_holding
    suspects = suspect_sign(session, account=account, raw_fetch=raw_fetch, difference=difference)
    if suspects:
        # A hint, never a gate (#638): the adjustment still posts.
        facts["suspect_sign"] = [str(row_id) for row_id in suspects]
    audit.record(
        session,
        actor_token_id=None,
        action="account.balance_true_up",
        entity_type="account",
        entity_id=account.id,
        after=facts,
    )
    events.emit(
        session,
        type_="account.balance_adjusted",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path, "currency": account.currency.strip(), **facts},
    )
    return Outcome(account, ADJUSTED, amount=difference, transaction_id=tx.id, **held_kw)


def suspect_sign(
    session: Session, *, account: Account, raw_fetch: RawFetch, difference: Decimal
) -> list[uuid.UUID]:
    """The rows of ``raw_fetch`` on ``account`` that would explain a true-up of
    ``difference`` as rows imported with the wrong sign (#638, decision 165):
    a backwards row of ledger amount ``a`` leaves the postings ``2a`` away
    from the broker, so the adjustment is ``-2a``. One row whose amount
    matches, else the rows sharing one normalized description whose sum
    matches; none when nothing does (a missing buy row gives ``-a``, which is
    the true-up's ordinary job). Exact Decimal comparison, identities and
    amounts only: no wording is read for meaning."""
    from purser.models import Posting, Transaction

    rows = session.execute(
        select(Transaction.id, Transaction.description, Posting.amount)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            Transaction.source_fetch_id == raw_fetch.id,
            Transaction.origin == core.Origin.IMPORT.value,
            Transaction.status.in_([core.Status.POSTED.value, core.Status.PENDING.value]),
            # A voided row counts zero, so it explains no difference (decision 174).
            ~voids.voided_clause(),
        )
        .order_by(Transaction.created_at, Transaction.id)
    ).all()
    # 2a == -d exactly: halving d would round when its last place is odd.
    single = [row.id for row in rows if 2 * Decimal(row.amount) == -difference]
    if single:
        return single[:1]
    groups: dict[str, list[Any]] = {}
    for row in rows:
        groups.setdefault(core.normalize_payee(row.description or ""), []).append(row)
    for members in groups.values():
        total = sum((Decimal(m.amount) for m in members), Decimal(0))
        if len(members) > 1 and 2 * total == -difference:
            return [m.id for m in members]
    return []


def true_up_ids(session: Session, tx_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of ``tx_ids`` are balance true-ups (one query, for the
    register's label)."""
    if not tx_ids:
        return set()
    return set(
        session.execute(
            select(BrokerageTrueUp.transaction_id).where(BrokerageTrueUp.transaction_id.in_(tx_ids))
        ).scalars()
    )
