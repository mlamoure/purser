"""Payee-level category overrides for a file import (issue #812, decision 166).

Pure: no I/O, no session, no ORM. The import planner (``purser.qif_import``)
asks ``Matcher.decide`` for every category line it is about to book — a flat
row is one line, a split row one per category line — and books the override's
category instead of the file's when one matches.

There is no second matcher here. The payee test is the rules engine's own
(``core.rules.text_matches`` over ``normalize_payee`` text, decision 46), and
the file account, the direction, the amount and the dates are a rules
``Predicate`` evaluated by ``core.rules.matches``, with the file's account name
in the account slot (issue #892 adds the amount and the dates: the rule
fields ``amount_exact``, ``amount_min``, ``amount_max`` and ``effective_from``,
and ``effective_to``, the inclusive last day). What this module adds is the
one condition a rule cannot have, the file's own category, the
first-match-wins order, and an index so a long list is not scanned for every
line.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from decimal import Decimal

from purser.core.ledger import normalize_payee
from purser.core.matching import TRANSFER_WINDOW_DEFAULT_DAYS, TRANSFER_WINDOW_MAX_DAYS
from purser.core.rules import Candidate, Direction, MatchMode, Predicate, matches

# The most overrides one request takes. A list is explained by pointing at one
# entry, which stops being true of a list nobody can read through.
MAX_OVERRIDES = 2000

# How many days apart the two sides of an unlinked transfer an ``[Account]``
# entry sends may be dated and still pair (issue #893): the household transfer
# window's default (decision 195; a file import is pure, so it takes the
# default, not a changed setting: an entry's ``within_days`` says otherwise),
# and at most the widest window a ``transfer_link`` rule may set.
DEFAULT_WITHIN_DAYS = TRANSFER_WINDOW_DEFAULT_DAYS
MAX_WITHIN_DAYS = TRANSFER_WINDOW_MAX_DAYS

# How many payees' text results a Matcher remembers at once. Each holds the
# positions of every entry whose text matches that payee, so remembering
# every payee of a file with many distinct payees, under many entries that
# share a token, took memory in their product (issue #960).
TEXT_HITS_KEPT = 1024

# The most (line, entry) pairs one import may check (issue #970), by default:
# the planner passes the server's PURSER_IMPORT_MAX_OVERRIDE_CHECKS. A pair
# is a line and an entry whose normalized text the line's normalized payee
# contains as characters (``Matcher.pairs``), which bounds the entries the
# line's decision and near misses consult and its share of the explanation of
# the entries that match nothing. The text index itself costs nothing per
# entry. A file over the ceiling is refused before any matching starts
# (``check_pairs``).
MAX_PAIRS = 10_000_000


@dataclass(frozen=True)
class Override:
    """One entry of a request's ``category_overrides``.

    ``index`` is its position in that list, counting from 0: the name the
    preview, the result and the audit rows know it by. ``file_categories``
    None takes any line the file put under a category; a set takes only the
    lines under one of its names, and a ``None`` member names the lines the
    file left without a category.

    ``amount_exact``, ``amount_min`` and ``amount_max`` test the line's own
    signed amount after ``invert``, as ``direction`` does; ``effective_from``
    and ``effective_to`` the row's date, both days included (issue #892).
    ``within_days`` is for an ``[Account]`` target only: how many days apart
    the other register's side may be dated and still pair (issue #893), None
    for :data:`DEFAULT_WITHIN_DAYS`. ``balance_only`` (issue #983): the entry
    books the lines it decides as balance-only entries, against the system
    account its ``category`` then names, never a category.
    """

    index: int
    mode: MatchMode
    text: str
    category: str
    file_account: str | None = None
    direction: Direction | None = None
    file_categories: frozenset[str | None] | None = None
    note: str | None = None
    amount_exact: Decimal | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    effective_from: date_type | None = None
    effective_to: date_type | None = None
    within_days: int | None = None
    balance_only: bool = False

    @property
    def window(self) -> int:
        """The days an ``[Account]`` entry's transfer may pair across."""
        return DEFAULT_WITHIN_DAYS if self.within_days is None else self.within_days

    @property
    def has_amount(self) -> bool:
        return (self.amount_exact, self.amount_min, self.amount_max) != (None, None, None)

    @property
    def has_dates(self) -> bool:
        return (self.effective_from, self.effective_to) != (None, None)

    def takes(self, file_category: str | None) -> bool:
        """Whether a line the file has under ``file_category`` is in scope.
        A line without a category is never in scope unless asked for."""
        if self.file_categories is None:
            return file_category is not None
        return file_category in self.file_categories


class _Automaton:
    """Aho-Corasick over sequences of symbols (a normalized payee's tokens,
    or its characters): finds every needle in a sequence in time linear in
    the sequence and the needles found (issue #970).

    Each needle is added at the state its symbols lead to, as ``anchored``
    (found only at the sequence's start) or not (found anywhere). Positions
    may repeat across needles; each is returned once per state it ends at.
    """

    def __init__(self) -> None:
        self._children: list[dict[str, int]] = [{}]
        self._anchored: list[list[int]] = [[]]
        self._anywhere: list[list[int]] = [[]]
        self._fail: list[int] = [0]
        # The nearest state on the failure chain where a needle found
        # anywhere ends, or -1.
        self._output: list[int] = [-1]

    def add(self, symbols: Sequence[str], position: int, *, anchored: bool) -> None:
        state = 0
        for symbol in symbols:
            child = self._children[state].get(symbol)
            if child is None:
                child = len(self._children)
                self._children[state][symbol] = child
                self._children.append({})
                self._anchored.append([])
                self._anywhere.append([])
            state = child
        (self._anchored if anchored else self._anywhere)[state].append(position)

    def build(self) -> None:
        """Set the failure and output links; call once, after every add."""
        size = len(self._children)
        self._fail = [0] * size
        self._output = [-1] * size
        queue = list(self._children[0].values())
        for state in queue:  # breadth first: a state's failure is shallower
            for symbol, child in self._children[state].items():
                fall = self._fail[state]
                while fall and symbol not in self._children[fall]:
                    fall = self._fail[fall]
                link = self._children[fall].get(symbol, 0)
                self._fail[child] = link
                self._output[child] = link if self._anywhere[link] else self._output[link]
                queue.append(child)

    def at_start(self, symbols: Sequence[str]) -> list[int]:
        """The anchored needles that are a prefix of ``symbols``."""
        found: list[int] = []
        state = 0
        for symbol in symbols:
            state = self._children[state].get(symbol, -1)
            if state < 0:
                break
            found.extend(self._anchored[state])
        return found

    def anywhere(self, symbols: Sequence[str]) -> list[int]:
        """The needles found anywhere that occur in ``symbols``, each once."""
        reached: set[int] = set()
        state = 0
        for symbol in symbols:
            while state and symbol not in self._children[state]:
                state = self._fail[state]
            state = self._children[state].get(symbol, 0)
            reached.add(state)
        found: list[int] = []
        seen: set[int] = set()
        for start in reached:
            state = start if self._anywhere[start] else self._output[start]
            while state > 0 and state not in seen:
                seen.add(state)
                found.extend(self._anywhere[state])
                state = self._output[state]
        return found


class _TextIndex:
    """The entries whose payee text matches a normalized payee, and those
    whose text the payee contains as characters, without trying each entry
    (issue #970).

    A normalized string is lowercase letters and digits in tokens separated
    by single spaces (``normalize_payee``), so ``text_matches`` holds exactly
    when the needle's tokens are, for ``equals``, all of the payee's; for
    ``prefix``, its first tokens; for ``contains``, a run of consecutive
    tokens anywhere in it. Equals is a dictionary, prefix and contains a
    token automaton. A second automaton over characters finds the entries
    whose text the payee merely starts with or contains as characters: what
    the preview's explanation of an entry that matches nothing counts
    (#854), and what bounds every other count, since a token match is also
    a character match.
    """

    def __init__(self, needles: Sequence[str], modes: Sequence[MatchMode]) -> None:
        self._equals: dict[str, list[int]] = {}
        self._tokens = _Automaton()
        self._characters = _Automaton()
        for position, (needle, mode) in enumerate(zip(needles, modes, strict=True)):
            if not needle:
                continue  # text_matches never matches an empty needle
            self._characters.add(needle, position, anchored=True)
            self._characters.add(needle, position, anchored=False)
            if mode is MatchMode.EQUALS:
                self._equals.setdefault(needle, []).append(position)
            else:
                anchored = mode is MatchMode.PREFIX
                self._tokens.add(needle.split(" "), position, anchored=anchored)
        self._tokens.build()
        self._characters.build()

    def matching(self, haystack: str) -> list[int]:
        """Positions of the entries whose text matches, in list order."""
        tokens = haystack.split(" ")
        found = list(self._equals.get(haystack, ()))
        found += self._tokens.at_start(tokens)
        found += self._tokens.anywhere(tokens)
        return sorted(found)

    def starting(self, haystack: str) -> list[int]:
        """Positions of the entries whose text ``haystack`` starts with, as
        characters."""
        return self._characters.at_start(haystack)

    def containing(self, haystack: str) -> list[int]:
        """Positions of the entries whose text ``haystack`` contains, as
        characters: a superset of :meth:`matching` and :meth:`starting`."""
        return self._characters.anywhere(haystack)


class Matcher:
    """The first override, in list order, that matches a line.

    Text is indexed (:class:`_TextIndex`) so that a line consults only the
    entries whose payee text matches its payee and whose file account is the
    line's or unset: its candidates. Their other conditions are judged in
    list order, so the first entry that matches wins, as before (issue #970).
    A line costs its candidates, and :meth:`pairs` counts them before any
    matching starts. The candidates per (normalized payee, file account) are
    remembered, since a file repeats its payees, for at most
    :data:`TEXT_HITS_KEPT` of them at a time.
    """

    def __init__(self, overrides: Sequence[Override]) -> None:
        self._overrides = tuple(overrides)
        self._needles = tuple(normalize_payee(o.text) for o in self._overrides)
        # Per entry: its whole scope, and the parts of it a near miss is
        # explained by (``misses``): all of them rules predicates, so every
        # condition is judged by ``core.rules.matches`` alone.
        self._bases = tuple(
            Predicate(
                account_ids=None if o.file_account is None else frozenset({o.file_account}),
                direction=o.direction,
            )
            for o in self._overrides
        )
        self._amounts = tuple(
            Predicate(amount_exact=o.amount_exact, amount_min=o.amount_min, amount_max=o.amount_max)
            for o in self._overrides
        )
        self._dates = tuple(
            Predicate(effective_from=o.effective_from, effective_to=o.effective_to)
            for o in self._overrides
        )
        self._scopes = tuple(
            Predicate(
                account_ids=base.account_ids,
                direction=base.direction,
                amount_exact=o.amount_exact,
                amount_min=o.amount_min,
                amount_max=o.amount_max,
                effective_from=o.effective_from,
                effective_to=o.effective_to,
            )
            for o, base in zip(self._overrides, self._bases, strict=True)
        )
        self._index = _TextIndex(self._needles, [o.mode for o in self._overrides])
        self._text_hits: dict[tuple[str, str], tuple[int, ...]] = {}

    @property
    def overrides(self) -> tuple[Override, ...]:
        return self._overrides

    def _hits(self, haystack: str, file_account: str) -> tuple[int, ...]:
        """The candidates of a line: the positions of the overrides whose text
        matches and whose file account takes the line, in list order."""
        key = (haystack, file_account)
        hits = self._text_hits.get(key)
        if hits is None:
            hits = tuple(
                p
                for p in self._index.matching(haystack)
                if self._overrides[p].file_account in (None, file_account)
            )
            if len(self._text_hits) >= TEXT_HITS_KEPT:
                self._text_hits.clear()
            self._text_hits[key] = hits
        return hits

    def pairs(self, payees: Iterable[str | None], limit: int | None = None) -> int:
        """How many (line, entry) pairs an import of lines with these payees
        (one per line) can check, counted without checking any (issue
        #970): per line, the entries whose text its normalized payee
        contains as characters. That bounds the entries the line's decision
        and near misses consult (a text match is a character match) and its
        share of the explanation of the entries that match nothing. Stops
        counting once past ``limit``; each distinct payee is looked up once
        and only its count is kept."""
        limit = MAX_PAIRS if limit is None else limit
        counts: dict[str, int] = {}  # by normalized payee
        by_raw: dict[str | None, int] = {}  # by the payee as the file spells it
        total = 0
        for payee in payees:
            count = by_raw.get(payee)
            if count is None:
                haystack = normalize_payee(payee or "")
                count = counts.get(haystack)
                if count is None:
                    count = len(self._index.containing(haystack)) if haystack else 0
                    counts[haystack] = count
                by_raw[payee] = count
            total += count
            if total > limit:
                break
        return total

    def text_counts(
        self, payees: Iterable[str], positions: Iterable[int]
    ) -> dict[int, tuple[int, int, int]]:
        """For each entry at ``positions``: of the distinct normalized
        ``payees``, how many its text matches (in its mode), starts with and
        contains, as characters (#854). Costs each payee's character
        matches, not payees times entries."""
        wanted = set(positions)
        counts = {p: [0, 0, 0] for p in wanted}
        seen = 0
        for haystack in payees:
            seen += 1
            for column, found in enumerate(
                (
                    self._index.matching(haystack),
                    self._index.starting(haystack),
                    self._index.containing(haystack),
                )
            ):
                for p in set(found) & wanted:
                    counts[p][column] += 1
        for p in wanted:
            if not self._needles[p]:  # every string starts with and contains ""
                counts[p][1] = counts[p][2] = seen
        return {p: (c[0], c[1], c[2]) for p, c in counts.items()}

    def decide(
        self,
        *,
        file_account: str,
        payee: str | None,
        amount: Decimal,
        date: date_type,
        file_category: str | None,
    ) -> Override | None:
        """The override that decides this line's category, or None.

        ``amount`` is the line's own signed amount in the account's sign,
        after the request's ``invert``: a paycheck's tax line is a debit
        although the paycheck is a credit.
        """
        haystack = normalize_payee(payee or "")
        if not haystack:
            return None
        candidate = Candidate(account_id=file_account, amount=amount, date=date)
        for position in self._hits(haystack, file_account):
            override = self._overrides[position]
            if override.takes(file_category) and matches(self._scopes[position], candidate):
                return override
        return None

    def misses(
        self,
        *,
        file_account: str,
        payee: str | None,
        amount: Decimal,
        date: date_type,
        file_category: str | None,
    ) -> list[tuple[Override, bool, bool]]:
        """The entries whose payee, file account, direction and file
        categories take this line but whose amount or dates leave it out
        (issue #892), each as ``(entry, amount leaves it out, dates leave it
        out)``, in list order. Whatever entry decides the line is no concern
        here: a range that misses a line it was meant to take shows in the
        preview even when a later entry takes the line."""
        haystack = normalize_payee(payee or "")
        if not haystack:
            return []
        candidate = Candidate(account_id=file_account, amount=amount, date=date)
        out: list[tuple[Override, bool, bool]] = []
        for position in self._hits(haystack, file_account):
            override = self._overrides[position]
            if not (override.has_amount or override.has_dates):
                continue
            if not override.takes(file_category) or not matches(self._bases[position], candidate):
                continue
            by_amount = not matches(self._amounts[position], candidate)
            by_dates = not matches(self._dates[position], candidate)
            if by_amount or by_dates:
                out.append((override, by_amount, by_dates))
        return out


def check_pairs(pairs: int, lines: int, entries: int, limit: int | None = None) -> None:
    """Refuse an import whose override matching could check more than
    ``limit`` (default :data:`MAX_PAIRS`) (line, entry) pairs (issue #970).
    ``pairs`` is :meth:`Matcher.pairs` over the import's ``lines``."""
    limit = MAX_PAIRS if limit is None else limit
    if pairs > limit:
        raise OverrideWorkError(
            f"category_overrides: the payees of this file's {lines:,} lines contain the payee "
            f"text of its {entries:,} entries more than {limit:,} times in all, and each time is "
            f"a line one entry has to be checked against; one import checks at most {limit:,} "
            "(PURSER_IMPORT_MAX_OVERRIDE_CHECKS on the server). Use fewer entries whose text "
            "the same payees contain (one entry can take every amount and date of a payee), "
            "or import the file in parts, by account or by years"
        )


class OverrideWorkError(ValueError):
    """An import whose override matching is over :data:`MAX_PAIRS`."""
