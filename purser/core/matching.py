"""Pure matching logic: agreement, resemblance, variance (DESIGN §5).

A schedule's occurrence is judged by the schedule's three criteria, the bank's
text, the amount and the date (``core.criteria``, #1622): a bank row that
meets all three may match on its own, and one that misses some may still be
suggested. The score here says only how alike two rows are. It orders
suggestions and is recorded on the match; it never decides one. An expected
row no schedule made (a hand entry, an uncleared imported row) has no criteria
(decision 222): it fits a bank row of exactly its signed amount inside the
household's entry match window, and the only fit both ways is certain
(``entry_fits``, ``entry_match``).
"""

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from enum import StrEnum
from typing import Literal
from uuid import UUID

from purser.core import ledger, rules

DATE_WINDOW_DAYS = 5
# The household's entry match window (decision 222): how many days a bank
# row's date may be from a one-off entry's (an expected row no schedule made)
# and still settle it. A setting (``app_settings.entry_match_days``, 0 to
# ENTRY_MATCH_MAX_DAYS); the service layer reads it and passes it in.
ENTRY_MATCH_DEFAULT_DAYS = 5
ENTRY_MATCH_MAX_DAYS = 14

WEIGHT_PAYEE = Decimal("0.45")
WEIGHT_DATE = Decimal("0.35")
WEIGHT_AMOUNT = Decimal("0.20")

# |variance| / |expected| above this emits a variance.threshold event.
VARIANCE_EVENT_THRESHOLD = Decimal("0.25")

# Two suggestions this close are one question (#512): the better is proposed as
# ``ambiguous``, and neither replaces the other (decision 213).
AMBIGUITY_MARGIN = 0.10

AMOUNT_MATCH_MODES = ("exact", "within", "any")
# A schedule's bank-text rule (decision 224): ``automatic`` looks for the
# payee's words; ``equals`` and ``contains`` name the bank's text.
PAYEE_MATCH_MODES = ("automatic", "equals", "contains")
# A text looked for inside longer words needs this many letters or digits
# (#1622): a shorter one would agree with nearly every bank row.
ANYWHERE_MIN_CHARACTERS = 4
# Why a pair was proposed rather than confirmed (matches.review_reason).
# ``recommend``: certain, but the household option says every match waits for
# approval (decision 186).
REVIEW_REASONS = ("estimate", "ambiguous", "payee", "difference", "returned", "recommend")


class Tier(StrEnum):
    """What a pair is worth: ``auto`` may match on its own, ``proposed`` is
    suggested for a person to confirm."""

    AUTO = "auto"
    PROPOSED = "proposed"
    NONE = "none"


Criterion = Literal["bank_text", "amount", "date"]


@dataclass(frozen=True)
class Agreement:
    """Which of a schedule's three criteria a bank row meets."""

    bank_text: bool
    amount: bool
    date: bool

    @property
    def matches(self) -> bool:
        return self.bank_text and self.amount and self.date

    @property
    def failed(self) -> list[Criterion]:
        """Those it does not meet, in the order a card names them."""
        met: dict[Criterion, bool] = {
            "bank_text": self.bank_text,
            "amount": self.amount,
            "date": self.date,
        }
        return [name for name, ok in met.items() if not ok]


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
    provisional_schedule_hold: bool = False
    currency: str = "USD"
    # Candidate side only: the bank row's text agrees with its schedule's, so
    # it scores as the same payee (payee term 1.0) whatever its wording.
    payee_agreed: bool = False


@dataclass(frozen=True)
class Scored:
    expected_id: UUID
    candidate_id: UUID
    score: float
    variance: Decimal  # posted - expected: the posted amount wins
    tier: Tier = Tier.NONE
    # The expected amount the variance is measured against, the criteria an
    # occurrence's row meets (None for a row no schedule made), and whether
    # something else competes for the pair (DESIGN §5.6).
    expected_amount: Decimal = Decimal(0)
    agreement: Agreement | None = None
    ambiguous: bool = False

    @property
    def rank(self) -> tuple[bool, float]:
        """A row that meets every criterion before any that does not, then
        by resemblance."""
        return self.tier is Tier.AUTO, self.score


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


def compatible(expected: MatchInput, candidate: MatchInput) -> bool:
    """Whether the two rows can be one payment at all: the same direction,
    currency and account, and for two transfers the same other account.
    What every match needs, an explicit one included; dates, amounts and
    payees are for the score."""
    return not (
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


def search_rank(
    expected: MatchInput, candidate: MatchInput, *, payee_agreed: bool
) -> tuple[bool, bool, Decimal, int]:
    """Order Find transaction by an exact amount, then payee agreement,
    then the smallest amount difference and nearest date."""
    difference = abs(candidate.amount - expected.amount)
    return difference != 0, not payee_agreed, difference, abs((candidate.date - expected.date).days)


def score(expected: MatchInput, candidate: MatchInput) -> Scored:
    """How alike the two rows are, from 0 to 1: the payee, the date and the
    amount, weighted. 0 for rows that cannot be one payment or are more than
    ``DATE_WINDOW_DAYS`` apart. It decides nothing (``tier`` stays none)."""
    d = date_score(expected.date, candidate.date)
    total = 0.0
    if d > 0.0 and compatible(expected, candidate):
        if candidate.payee_agreed or (
            expected.counterparty_account_id is not None
            and expected.counterparty_account_id == candidate.counterparty_account_id
        ):
            # The same counterparty account is the same "who" (issue #232).
            p = 1.0
        else:
            p = payee_similarity(expected.normalized_payee, candidate.normalized_payee)
        a = amount_score(expected.amount, candidate.amount)
        total = float(
            WEIGHT_PAYEE * Decimal(str(p))
            + WEIGHT_DATE * Decimal(str(d))
            + WEIGHT_AMOUNT * Decimal(str(a))
        )
    return Scored(
        expected_id=expected.id,
        candidate_id=candidate.id,
        score=round(total, 4),
        variance=candidate.amount - expected.amount,
        expected_amount=expected.amount,
    )


def entry_fits(entry: MatchInput, row: MatchInput, *, days: int) -> bool:
    """Whether a bank row fits a one-off entry (decision 222): the same
    account and currency, exactly the entry's signed amount, and dates at
    most ``days`` apart. The payee plays no part. Both sides are seen
    through the leg on the account being matched; an input that names no
    account skips that check, as in :func:`score`.

    A bank row with two real legs (a transfer, merged or converted:
    ``counterparty_account_id`` set) fits only an entry that is itself a
    transfer between the same two accounts. For a flat entry it is no fit at
    all: the pool holds transfers so that an expected transfer settles
    against the merge, never so that a purchase does. A transfer entry
    still fits the one-sided bank row of either of its sides."""
    return (
        entry.amount == row.amount
        and entry.currency == row.currency
        and (
            entry.account_id is None or row.account_id is None or entry.account_id == row.account_id
        )
        and (
            row.counterparty_account_id is None
            or row.counterparty_account_id == entry.counterparty_account_id
        )
        and abs((row.date - entry.date).days) <= days
    )


def entry_match(entry: MatchInput, fits: Sequence[MatchInput], *, contested: bool) -> Scored | None:
    """A one-off entry's decision over the bank rows that fit it
    (:func:`entry_fits`), in the shape an occurrence's row is answered in (decision
    222). No fit: None. **The only fit both ways** is certain (the auto
    tier): one fitting row, and no other open expected row could claim it
    (``contested``, the caller's reading of the other rows). Anything else
    is a question for review: the nearest-dated fit (then the lowest id) at
    the proposed tier, ``ambiguous``. A fit carries no variance (a two-leg
    entry's fit may be seen through either of its accounts), and its score
    is 1.0: nothing was weighed."""
    by_id = {row.id: row for row in fits}
    if not by_id:
        return None
    chosen = min(by_id.values(), key=lambda row: (abs((row.date - entry.date).days), str(row.id)))
    sole = len(by_id) == 1 and not contested
    return Scored(
        expected_id=entry.id,
        candidate_id=chosen.id,
        score=1.0,
        variance=Decimal(0),
        tier=Tier.AUTO if sole else Tier.PROPOSED,
        expected_amount=entry.amount,
        ambiguous=not sole,
    )


@dataclass(frozen=True)
class BankText:
    """One text a schedule's bank-text rule looks for (#1622). ``anywhere``
    also finds it inside a longer word, and then it needs at least
    ``ANYWHERE_MIN_CHARACTERS`` letters or digits (``bank_text_size``)."""

    text: str
    anywhere: bool = False


@dataclass(frozen=True)
class PayeeRule:
    """A schedule's bank-text rule: ``equals`` with one text, or ``contains``
    with a list, where any text that agrees is enough. ``automatic`` names no
    text and has no rule (None where a rule is read)."""

    mode: str
    texts: tuple[BankText, ...]


def bank_text_size(text: str) -> int:
    """How many letters and digits a rule's text has once normalized."""
    return len(ledger.normalize_payee(text).replace(" ", ""))


def _text_agrees(mode: str, wanted: BankText, side: str) -> bool:
    haystack, needle = ledger.normalize_payee(side), ledger.normalize_payee(wanted.text)
    if mode == "equals":
        return rules.text_matches(haystack, needle, rules.MatchMode.EQUALS)
    if wanted.anywhere and bank_text_size(wanted.text) >= ANYWHERE_MIN_CHARACTERS:
        return needle in haystack
    return rules.text_matches(haystack, needle, rules.MatchMode.CONTAINS)


def payee_rule_passes(rule: PayeeRule, *, payee: str | None, description: str | None) -> bool:
    """Whether a bank row passes a schedule's bank-text rule (decision 224).
    Both sides are normalized (``normalize_payee``); ``equals`` = the text is
    the row's payee name or its description, ``contains`` = one of the texts
    is in either, as a run of whole words (``rules.text_matches``: ``ridge``
    never matches inside ``bridge toll``) or, marked ``anywhere``, inside a
    word too. A text that normalizes to nothing passes no row."""
    return any(
        _text_agrees(rule.mode, wanted, side)
        for wanted in rule.texts
        for side in (payee, description)
        if side
    )


def review_reason(scored: Scored) -> str:
    """Why a pair is proposed rather than confirmed (#705), the first that
    applies: something competes for it (``ambiguous``), the bank's text does
    not agree (``payee``), the amount does not (``price_changed``), else the
    date does not (``difference``)."""
    agreement = scored.agreement
    if scored.ambiguous or agreement is None:
        return "ambiguous"
    if not agreement.bank_text:
        return "payee"
    return "difference" if agreement.amount else "price_changed"


@dataclass(frozen=True)
class AmountMatch:
    """How far a bank row may differ from a schedule's occurrence for the
    match to be certain (decisions 142 and 186): ``exact`` the same amount,
    ``within`` an amount or a percent (either one passing is enough), ``any``
    any amount; ``days`` bounds the date difference in every mode."""

    mode: str
    amount: Decimal | None = None
    percent: Decimal | None = None
    days: int = 3


def within_tolerance(rule: AmountMatch, expected_amount: Decimal, variance: Decimal) -> bool:
    """Whether a difference of ``variance`` against ``expected_amount`` is
    inside the rule's tolerance: ``exact`` no difference, ``any`` every
    amount, ``within`` an absolute difference up to ``amount`` or up to
    ``percent`` of the scheduled amount."""
    if rule.mode == "any":
        return True
    if rule.mode == "exact":
        return variance == 0
    difference = abs(variance)
    if rule.amount is not None and difference <= rule.amount:
        return True
    return (
        rule.percent is not None
        and expected_amount != 0
        and difference * 100 <= abs(expected_amount) * rule.percent
    )


def dates_agree(rule: AmountMatch, gap_days: int) -> bool:
    """Whether two dates ``gap_days`` apart are inside the schedule's days."""
    return abs(gap_days) <= rule.days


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


# The household's transfer window (decision 195): how many days apart two
# bank rows may be and still pair as a transfer the standard way, on their own
# when certain and otherwise as a recommendation. A setting
# (``app_settings.transfer_window_days``, 0 to TRANSFER_WINDOW_SETTING_MAX_DAYS);
# the service layer reads it and passes it in, core stays pure.
TRANSFER_WINDOW_DEFAULT_DAYS = 5
TRANSFER_WINDOW_SETTING_MAX_DAYS = 7
# The recommendation band: past the household window and up to this many days
# apart a pair is only recommended (a card, the register's candidate), never
# linked on its own. A transfer_link rule's own wider window reaches farther.
TRANSFER_RECOMMEND_DAYS = 7
# The widest window a transfer_link rule may declare for its own account pair
# (decision 66). Two calendar weeks covers slow ACH and holiday settlement, and
# it is at most half the shortest month, so a monthly pair's leg can be inside
# the window of only one occurrence of its counterpart. Past that, pairing by
# exact amount alone is a categorization decision, not a pairing one.
TRANSFER_WINDOW_MAX_DAYS = 14

# The date window for one (outgoing, incoming) pair, or None when that pair
# may not pair at all. ``detect_transfer_pairs`` takes one, or a number of
# days for every pair.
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


@dataclass(frozen=True)
class TransferSide:
    """The side of a scheduled transfer a bank row is on: the other account's
    name, and whether the money arrives here."""

    other_account: str
    receiving: bool


def names_transfer(text: str, side: TransferSide) -> bool:
    """Whether a bank text names the scheduled transfer it may be a side of
    (decision 422). Where the money arrives a transfer word or the other
    account's name does (a credit on a card carrying "PAYMENT" is a payment
    to it); where it leaves only the name does: a checking account carries
    "PAYMENT" debits for every biller."""
    if side.receiving:
        return has_transfer_signal(text=text, counterparty_name=side.other_account)
    return mentions_counterparty(text, side.other_account)


def _may_pair(out: MatchInput, inc: MatchInput) -> bool:
    """The structural pairing constraints, before amount and window: never
    the same account (issue #173), and a held leg (``pair_account_id``,
    issue #270) only with an unheld row on the account it is held for."""
    if out.account_id is not None and out.account_id == inc.account_id:
        return False
    if (
        out.pair_account_id is not None
        and inc.pair_account_id is not None
        and not (out.provisional_schedule_hold and inc.provisional_schedule_hold)
    ):
        return False
    if out.pair_account_id is not None and inc.account_id != out.pair_account_id:
        return False
    return inc.pair_account_id is None or out.account_id == inc.pair_account_id


def detect_transfer_pairs(
    transactions: list[MatchInput], *, window: PairWindow | int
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
    out; a number is the same window for every pair (the household's
    transfer window, which the caller reads, decision 195). The widened pass
    over the account pairs that transfer_link rules declare (decision 66)
    passes a function, run on the rows the standard window left unpaired; so
    does every caller that rules a pair out — a pair a human unlinked or
    rejected — which must happen here, inside the greedy loop, for the same
    reason as the account checks. The greedy order is the same either way:
    outgoing rows by date, each taking the incoming row nearest its own date
    that fits (decision 205).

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
    used: set[UUID] = set()
    for out, fits in _fits(transactions, window):
        free = next((fit for fit in fits if fit[1].id not in used), None)
        if free is None:
            continue
        gap, inc = free
        candidates.append(
            TransferCandidate(
                outgoing_id=out.id, incoming_id=inc.id, amount=inc.amount, date_gap_days=gap
            )
        )
        used.add(inc.id)
    return candidates


def _fits(
    transactions: list[MatchInput], window: PairWindow | int
) -> Iterator[tuple[MatchInput, list[tuple[int, MatchInput]]]]:
    """Each outgoing row in date order (stable), with every incoming row
    that fits it: exactly the opposite amount, allowed by ``_may_pair`` and
    within the pair's window, as ``(gap, row)`` nearest date first, then the
    earlier date, then the order given (decision 205)."""
    by_amount: dict[Decimal, list[MatchInput]] = {}
    for inc in sorted((t for t in transactions if t.amount > 0), key=lambda t: t.date):
        by_amount.setdefault(inc.amount, []).append(inc)
    dates_of = {amount: [inc.date for inc in bucket] for amount, bucket in by_amount.items()}
    reach = timedelta(days=TRANSFER_WINDOW_MAX_DAYS)
    for out in sorted((t for t in transactions if t.amount < 0), key=lambda t: t.date):
        bucket = by_amount.get(-out.amount)
        if bucket is None:
            continue
        latest = out.date + reach
        fits: list[tuple[int, int, MatchInput]] = []
        for index in range(bisect_left(dates_of[-out.amount], out.date - reach), len(bucket)):
            inc = bucket[index]
            if inc.date > latest:
                break
            if not _may_pair(out, inc):
                continue
            limit = window if isinstance(window, int) else window(out, inc)
            if limit is None:
                continue
            gap = abs((inc.date - out.date).days)
            if gap <= min(limit, TRANSFER_WINDOW_MAX_DAYS):
                fits.append((gap, index, inc))
        fits.sort(key=lambda fit: (fit[0], fit[1]))
        yield out, [(gap, inc) for gap, _, inc in fits]


def exact_fits(
    transactions: list[MatchInput], *, window: PairWindow | int
) -> list[TransferCandidate]:
    """Every pair that fits (decision 205), where :func:`detect_transfer_pairs`
    gives each row one partner: a row with two exactly opposite candidates
    inside the window appears in both pairs. Outgoing rows in date order,
    each one's candidates nearest date first."""
    return [
        TransferCandidate(
            outgoing_id=out.id, incoming_id=inc.id, amount=inc.amount, date_gap_days=gap
        )
        for out, fits in _fits(transactions, window)
        for gap, inc in fits
    ]


def sole_pairs[K, V](pairs: Sequence[tuple[K, V]]) -> set[tuple[K, V]]:
    """The pairs whose two ends each appear in no other pair: the only fit
    both ways. A row with a second candidate is never certain (decisions 196
    and 205). A function of the set of pairs, not of their order."""
    lefts = Counter(a for a, _ in pairs)
    rights = Counter(b for _, b in pairs)
    return {(a, b) for a, b in pairs if lefts[a] == 1 and rights[b] == 1}


def sole_fits(fits: Sequence[TransferCandidate]) -> list[TransferCandidate]:
    """The fits whose two rows have no other fit, in the order given."""
    sole = sole_pairs([(f.outgoing_id, f.incoming_id) for f in fits])
    return [f for f in fits if (f.outgoing_id, f.incoming_id) in sole]


def _surely_outgoing[K](pairs: Collection[tuple[K, K]]) -> set[K]:
    """The outgoing rows (each pair's first) of :func:`surely_paired`."""
    partners: dict[K, list[K]] = {}
    for out, inc in pairs:
        partners.setdefault(out, []).append(inc)
    outgoing_of: dict[K, K] = {}
    incoming_of: dict[K, K] = {}
    # As many pairs as possible: each outgoing row takes a free partner, or
    # one whose own outgoing row can move on to another.
    for start in partners:
        reached_from: dict[K, K] = {}
        queue = [start]
        for out in queue:
            free = None
            for inc in partners[out]:
                if inc in reached_from:
                    continue
                reached_from[inc] = out
                if inc not in outgoing_of:
                    free = inc
                    break
                queue.append(outgoing_of[inc])
            if free is None:
                continue
            step: K | None = free
            while step is not None:
                owner = reached_from[step]
                before = incoming_of.get(owner)
                outgoing_of[step], incoming_of[owner] = owner, step
                step = before
            break
    # A row left over could have been any whose partner it can take in turn.
    spare = [out for out in partners if out not in incoming_of]
    doubtful = set(spare)
    for out in spare:
        for inc in partners[out]:
            if (owner := outgoing_of[inc]) not in doubtful:
                doubtful.add(owner)
                spare.append(owner)
    return partners.keys() - doubtful


def surely_paired[K](pairs: Collection[tuple[K, K]]) -> set[K]:
    """The rows that have a partner however as many of the ``pairs`` as
    possible are formed. Two payments of one amount can each fit both rows on
    the other account: which row is whose is then open, but not that each has
    one. With one row there for two payments it is open for both."""
    return _surely_outgoing(pairs) | _surely_outgoing([(inc, out) for out, inc in pairs])


@dataclass(frozen=True)
class EveryFit:
    """A stage that lists every fit (:func:`exact_fits`): a row with two
    candidates is in both pairs, so neither is taken for certain (decision
    205). A plain window is a stage that gives each row one partner."""

    window: PairWindow | int


Stage = PairWindow | int | EveryFit


def pair_in_stages(
    transactions: list[MatchInput],
    *,
    stages: Sequence[Stage],
    wait: Collection[UUID] = frozenset(),
) -> list[TransferCandidate]:
    """Transfer candidates in stages (decisions 195, 205): each stage pairs
    only the rows the stages before it left without a partner, so a later,
    wider stage never changes an earlier stage's pair. The candidate list
    lists every fit inside the household window, then inside a
    transfer_link rule's own wider window (``EveryFit``), then gives each
    row left one partner in the recommendation band.

    In a one-partner stage the rows in ``wait`` (bank-pending rows) pair
    only after the others, and only into a pair that holds one of them: a
    pending row never takes a posted row's counterpart (#386). Pairs come
    back stage by stage.
    """
    found: list[TransferCandidate] = []
    rest = list(transactions)
    for stage in stages:
        if isinstance(stage, EveryFit):
            pairs = exact_fits(rest, window=stage.window)
            used = {i for p in pairs for i in (p.outgoing_id, p.incoming_id)}
        else:
            first = [t for t in rest if t.id not in wait] if wait else rest
            pairs = detect_transfer_pairs(first, window=stage)
            used = {i for p in pairs for i in (p.outgoing_id, p.incoming_id)}
            if wait:
                left = [t for t in rest if t.id not in used]
                if any(t.id in wait for t in left):
                    later = [
                        p
                        for p in detect_transfer_pairs(left, window=stage)
                        if p.outgoing_id in wait or p.incoming_id in wait
                    ]
                    pairs += later
                    used |= {i for p in later for i in (p.outgoing_id, p.incoming_id)}
        found += pairs
        rest = [t for t in rest if t.id not in used]
    return found
