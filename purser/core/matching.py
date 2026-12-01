"""Pure matching logic: scoring, tiers, variance (DESIGN §5).

Amount is weighted SOFTLY by design — payee + date agreement with a
different amount is still a confident match; the difference is recorded as
variance, which is signal (estimates improve, threshold alerts fire).
"""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from enum import StrEnum
from uuid import UUID

from purser.core import ledger

DATE_WINDOW_DAYS = 5
AUTO_THRESHOLD = 0.80
PROPOSE_THRESHOLD = 0.55

WEIGHT_PAYEE = Decimal("0.45")
WEIGHT_DATE = Decimal("0.35")
WEIGHT_AMOUNT = Decimal("0.20")

# |variance| / |expected| above this emits a variance.threshold event.
VARIANCE_EVENT_THRESHOLD = Decimal("0.25")

# Two viable candidates this close make the best one ambiguous (#512): it is
# proposed for review, never auto-matched.
AMBIGUITY_MARGIN = 0.10

# A schedule's auto-confirm rule (#705, decision 142) confirms a bank row only
# when "who" agrees at least this well: the payee term of the score, 1.0 for a
# shared counterparty account. The amount and the date are the rule's to judge.
RULE_PAYEE_MIN = 0.8

AUTO_CONFIRM_MODES = ("ask", "within", "any")
# Why a pair was proposed rather than confirmed (matches.review_reason).
REVIEW_REASONS = ("estimate", "ambiguous", "payee", "difference", "returned")


class Tier(StrEnum):
    AUTO = "auto"
    PROPOSED = "proposed"
    NONE = "none"


@dataclass(frozen=True)
class MatchInput:
    """A transaction reduced to what matching needs (real-account leg)."""

    id: UUID
    date: date_type
    amount: Decimal  # the real-account delta
    normalized_payee: str
    # Real-leg account (issue #173): transfer pairing must never consume an
    # incoming row on the SAME account (a reversal/return) — greedy pairing
    # with a post-hoc filter silently lost the true cross-account
    # counterpart. None (expected↔posted matching) skips the check.
    account_id: UUID | None = None
    # The other real account of a two-leg row (issue #232): an expected
    # transfer and a merged transfer that agree on it agree on "who" as
    # surely as two payee strings ever could — merged rows carry no payee.
    counterparty_account_id: UUID | None = None
    # Transfer pairing only (issue #270, decision 65): a bank leg with a live
    # match (proposed or confirmed) to an expected TRANSFER is still half of
    # that transfer, so it stays in the pairing pool — but may pair only with
    # a row on this account (the expected's other side), and never with
    # another held row (one merged transfer cannot settle two expecteds).
    # None = unconstrained.
    pair_account_id: UUID | None = None
    # Expected side only (#512, decision 108): the occurrence's amount / date
    # is an estimate, so agreeing with it is evidence for a proposal but can
    # never be what makes a match certain (the auto tier).
    currency: str = "USD"
    amount_estimated: bool = False
    date_estimated: bool = False


@dataclass(frozen=True)
class Scored:
    expected_id: UUID
    candidate_id: UUID
    score: float
    variance: Decimal  # posted - expected: the posted amount wins
    tier: Tier
    # The parts a schedule's auto-confirm rule and the review card read
    # (#705): the payee term (1.0 for a shared counterparty), the days between
    # the two dates, the expected amount the variance is measured against,
    # whether the estimate made the amount or the date uncertain, and whether
    # another candidate scored within AMBIGUITY_MARGIN.
    payee: float = 0.0
    date_gap: int = 0
    expected_amount: Decimal = Decimal(0)
    estimated: bool = False
    ambiguous: bool = False


def payee_similarity(a: str, b: str) -> float:
    """Similarity of two already-normalized payee strings in [0, 1]."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b).ratio()
    tokens_a, tokens_b = set(a.split()), set(b.split())
    jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    return max(seq, jaccard)


def date_score(expected: date_type, candidate: date_type) -> float:
    delta = abs((candidate - expected).days)
    if delta > DATE_WINDOW_DAYS:
        return 0.0
    return 1.0 - (delta / (DATE_WINDOW_DAYS + 1))


def amount_score(expected: Decimal, candidate: Decimal) -> float:
    """Soft closeness in [0, 1]; opposite signs never score."""
    if expected == 0 or candidate == 0:
        return 0.0
    if (expected > 0) != (candidate > 0):
        return 0.0
    denominator = max(abs(expected), abs(candidate))
    relative_gap = abs(candidate - expected) / denominator
    return float(max(Decimal(0), 1 - relative_gap))


def score(expected: MatchInput, candidate: MatchInput) -> Scored:
    d = date_score(expected.date, candidate.date)
    incompatible = (
        expected.amount * candidate.amount <= 0
        or expected.currency != candidate.currency
        or (
            expected.account_id is not None
            and candidate.account_id is not None
            and expected.account_id != candidate.account_id
        )
        or (
            expected.counterparty_account_id is not None
            and candidate.counterparty_account_id is not None
            and expected.counterparty_account_id != candidate.counterparty_account_id
        )
    )
    p = 0.0
    if d == 0.0 or incompatible:
        tier_score = certain_score = 0.0
    else:
        if (
            expected.counterparty_account_id is not None
            and expected.counterparty_account_id == candidate.counterparty_account_id
        ):
            p = 1.0  # same counterparty account = same "who" (issue #232)
        else:
            p = payee_similarity(expected.normalized_payee, candidate.normalized_payee)
        a = amount_score(expected.amount, candidate.amount)
        payee_term = WEIGHT_PAYEE * Decimal(str(p))
        date_term = WEIGHT_DATE * Decimal(str(d))
        amount_term = WEIGHT_AMOUNT * Decimal(str(a))
        tier_score = float(payee_term + date_term + amount_term)
        # The certain part (#512): what is left once the estimated terms are
        # taken out. Only that may reach the auto tier.
        certain_score = float(
            payee_term
            + (Decimal(0) if expected.date_estimated else date_term)
            + (Decimal(0) if expected.amount_estimated else amount_term)
        )
    if certain_score >= AUTO_THRESHOLD and not (
        expected.amount_estimated or expected.date_estimated
    ):
        tier = Tier.AUTO
    elif tier_score >= PROPOSE_THRESHOLD:
        tier = Tier.PROPOSED
    else:
        tier = Tier.NONE
    return Scored(
        expected_id=expected.id,
        candidate_id=candidate.id,
        score=round(tier_score, 4),
        variance=candidate.amount - expected.amount,
        tier=tier,
        payee=p,
        date_gap=abs((candidate.date - expected.date).days),
        expected_amount=expected.amount,
        estimated=expected.amount_estimated or expected.date_estimated,
    )


def best_match(expected: MatchInput, candidates: list[MatchInput]) -> Scored | None:
    """The best viable candidate. An auto-tier best is AMBIGUOUS when another
    viable candidate scores within ``AMBIGUITY_MARGIN`` of it (#512): two
    similar deposits near a reimbursement's date are a question for review,
    so the best is proposed instead of settled."""
    scored = [score(expected, c) for c in candidates]
    viable = [s for s in scored if s.tier is not Tier.NONE]
    if not viable:
        return None
    best = max(viable, key=lambda s: s.score)
    if any(
        s.candidate_id != best.candidate_id and s.score >= best.score - AMBIGUITY_MARGIN
        for s in viable
    ):
        return replace(best, tier=Tier.PROPOSED, ambiguous=True)
    return best


def review_reason(scored: Scored) -> str:
    """Why a viable pair is proposed rather than confirmed (#705), the first
    that applies: another candidate is as likely (``ambiguous``), the payee
    does not agree (``payee``), the occurrence is an estimate (``estimate``),
    else the amount or the date is too far off (``difference``)."""
    if scored.ambiguous:
        return "ambiguous"
    if scored.payee < RULE_PAYEE_MIN:
        return "payee"
    if scored.estimated:
        return "estimate"
    return "difference"


@dataclass(frozen=True)
class AutoConfirm:
    """A schedule's auto-confirm rule (decision 142). ``within`` needs
    ``amount`` or ``percent`` (either one passing is enough); ``days`` bounds
    the date difference for both modes."""

    mode: str
    amount: Decimal | None = None
    percent: Decimal | None = None
    days: int = 3


def within_tolerance(rule: AutoConfirm, expected_amount: Decimal, variance: Decimal) -> bool:
    """Whether a difference of ``variance`` against ``expected_amount`` is
    inside the rule's tolerance: ``any`` takes every amount, ``within`` an
    absolute difference up to ``amount`` or up to ``percent`` of the scheduled
    amount."""
    if rule.mode == "any":
        return True
    if rule.mode != "within":
        return False
    difference = abs(variance)
    if rule.amount is not None and difference <= rule.amount:
        return True
    return (
        rule.percent is not None
        and expected_amount != 0
        and difference * 100 <= abs(expected_amount) * rule.percent
    )


def rule_confirms(rule: AutoConfirm | None, scored: Scored) -> bool:
    """Whether a schedule's rule settles this viable pair without review: a
    rule other than ``ask``, one candidate only, the payee agreeing, the date
    inside the rule's days and the amount inside its tolerance. Account,
    direction and currency already agree, or the pair would not be viable."""
    return (
        rule is not None
        and rule.mode in ("within", "any")
        and scored.tier is not Tier.NONE
        and not scored.ambiguous
        and scored.payee >= RULE_PAYEE_MIN
        and scored.date_gap <= rule.days
        and within_tolerance(rule, scored.expected_amount, scored.variance)
    )


def variance_ratio(expected_amount: Decimal, variance: Decimal) -> Decimal | None:
    if expected_amount == 0:
        return None
    return (variance / abs(expected_amount)).quantize(Decimal("0.0001"))


def exceeds_variance_threshold(expected_amount: Decimal, variance: Decimal) -> bool:
    ratio = variance_ratio(expected_amount, variance)
    return ratio is not None and abs(ratio) > VARIANCE_EVENT_THRESHOLD


@dataclass(frozen=True)
class TransferCandidate:
    outgoing_id: UUID
    incoming_id: UUID
    amount: Decimal
    date_gap_days: int


TRANSFER_WINDOW_DAYS = 3
# The widest window a transfer_link rule may declare for its own account pair
# (decision 66). Two calendar weeks covers slow ACH and holiday settlement, and
# it is at most half the shortest month, so a monthly pair's leg can be inside
# the window of only one occurrence of its counterpart. Past that, pairing by
# exact amount alone is a categorization decision, not a pairing one.
TRANSFER_WINDOW_MAX_DAYS = 14

# The date window for one (outgoing, incoming) pair, or None when that pair
# may not pair at all. ``detect_transfer_pairs`` defaults to the global
# TRANSFER_WINDOW_DAYS for every pair.
PairWindow = Callable[[MatchInput, MatchInput], int | None]

# Tokens (after normalize_payee) that mark a description as transfer-like.
# Matched as whole tokens, never substrings — "repayment" must not hit.
TRANSFER_KEYWORDS: frozenset[str] = frozenset(
    {"transfer", "xfer", "tfr", "payment", "pmt", "pymt", "autopay"}
)
_MIN_COUNTERPARTY_LEN = 4


def has_transfer_signal(*, text: str, counterparty_name: str) -> bool:
    """True when a transaction's text names the transfer for us: it carries a
    transfer/payment-style keyword token, or it mentions the counterparty
    account by name ("EXAMPLECARD ONLINE" seen from checking, when the card
    account is named "Example Card").

    Counterparty matching is boundary-aware, never bare substring — an
    account named "Ridge" must not match "BRIDGE TOLL". Two forms hit:
    the name as a whole-token phrase, or a text token that IS (or starts
    with) the space-squashed name ("examplecard" ~ "Example Card").

    The amount+window pairing stays the primary gate; this signal is what
    promotes a candidate pair to a deterministic auto-link (DESIGN §5).
    """
    normalized = ledger.normalize_payee(text)
    if not normalized:
        return False
    tokens = normalized.split()
    if TRANSFER_KEYWORDS & set(tokens):
        return True
    return mentions_counterparty(text, counterparty_name)


# Tokens too generic to identify an account on their own ("Example Card" is
# identified by "example", never by "card").
_GENERIC_NAME_TOKENS: frozenset[str] = frozenset(
    {"card", "cards", "credit", "bank", "loan", "auto", "account", "savings", "checking", "the"}
)


def mentions_counterparty(text: str, counterparty_name: str, *, loose: bool = False) -> bool:
    """Does the text name the counterparty account? Strict (the auto-link
    test): the whole name as a phrase, or a token that is/starts with the
    space-squashed name ("examplecard" ~ "Example Card"). ``loose`` (the
    new-liability scan, #234) additionally accepts the name's first
    identifying token as a whole token — "EXAMPLE AUTOPAY" names
    "Example Card" — still boundary-aware, never a bare substring, and never
    on a generic token like "card" or "bank"."""
    normalized = ledger.normalize_payee(text)
    counterparty = ledger.normalize_payee(counterparty_name)
    if not normalized or not counterparty:
        return False
    tokens = normalized.split()
    squashed = counterparty.replace(" ", "")
    if len(squashed) >= _MIN_COUNTERPARTY_LEN:
        if f" {counterparty} " in f" {normalized} ":
            return True
        if any(token.startswith(squashed) for token in tokens):
            return True
    if not loose:
        return False
    identifying = next(
        (
            t
            for t in counterparty.split()
            if len(t) >= _MIN_COUNTERPARTY_LEN and t not in _GENERIC_NAME_TOKENS
        ),
        None,
    )
    return identifying is not None and identifying in tokens


def _may_pair(out: MatchInput, inc: MatchInput) -> bool:
    """The structural pairing constraints, before amount and window: never
    the same account (issue #173), and a held leg (``pair_account_id``,
    issue #270) only with an unheld row on the account it is held for."""
    if out.account_id is not None and out.account_id == inc.account_id:
        return False
    if out.pair_account_id is not None and inc.pair_account_id is not None:
        return False
    if out.pair_account_id is not None and inc.account_id != out.pair_account_id:
        return False
    return inc.pair_account_id is None or out.account_id == inc.pair_account_id


def detect_transfer_pairs(
    transactions: list[MatchInput], *, window: PairWindow | None = None
) -> list[TransferCandidate]:
    """Opposite-amount pairs within the window -> merge candidates.

    Pairs by amount and date, and — when both sides carry ``account_id`` —
    never across the SAME account (issue #173: greedy consumption before
    the caller's cross-account filter silently retired an out-row whose
    true counterpart lived elsewhere). A held leg (``pair_account_id``)
    pairs only with its expected's other side, checked here for the same
    reason: inside the greedy loop, never as a post-filter (decision 65).
    Never merges — candidates only.

    ``window`` gives each pair its own date window, or None to rule the pair
    out; omitted, every pair gets the global ±TRANSFER_WINDOW_DAYS. The
    widened pass over the account pairs that transfer_link rules declare
    (decision 66) passes one, run on the rows the standard window left
    unpaired; so does every caller that rules a pair out — a pair a human
    unlinked or rejected — which must happen here, inside the greedy loop,
    for the same reason as the account checks. The greedy order is the same
    either way: outgoing rows by date, each taking the earliest-dated
    incoming row that fits.

    Only an incoming row of exactly the opposite amount can fit, so each
    outgoing row looks only at those (incoming rows bucketed by amount, each
    bucket in the same stable date order), and within its bucket only at the
    rows dated at most TRANSFER_WINDOW_MAX_DAYS from it, entered by binary
    search: no pair's window is wider (decision 66 caps a rule's window
    there, and a wider limit from ``window`` is clamped to it). The result is
    the full scan's, without its quadratic cost — even for a common round
    amount over years of history (#386 review).
    """
    candidates: list[TransferCandidate] = []
    outs = [t for t in transactions if t.amount < 0]
    by_amount: dict[Decimal, list[MatchInput]] = {}
    for inc in sorted((t for t in transactions if t.amount > 0), key=lambda t: t.date):
        by_amount.setdefault(inc.amount, []).append(inc)
    dates_of = {amount: [inc.date for inc in bucket] for amount, bucket in by_amount.items()}
    reach = timedelta(days=TRANSFER_WINDOW_MAX_DAYS)
    used: set[UUID] = set()
    for out in sorted(outs, key=lambda t: t.date):
        bucket = by_amount.get(-out.amount)
        if bucket is None:
            continue
        latest = out.date + reach
        for index in range(bisect_left(dates_of[-out.amount], out.date - reach), len(bucket)):
            inc = bucket[index]
            if inc.date > latest:
                break
            if inc.id in used:
                continue
            if not _may_pair(out, inc):
                continue
            limit = TRANSFER_WINDOW_DAYS if window is None else window(out, inc)
            if limit is None:
                continue
            limit = min(limit, TRANSFER_WINDOW_MAX_DAYS)
            gap = abs((inc.date - out.date).days)
            if gap <= limit:
                candidates.append(
                    TransferCandidate(
                        outgoing_id=out.id,
                        incoming_id=inc.id,
                        amount=inc.amount,
                        date_gap_days=gap,
                    )
                )
                used.add(inc.id)
                break
    return candidates
