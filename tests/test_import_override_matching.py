"""Override matching costs the lines, not lines times entries (issue #970).

``core.import_overrides.Matcher`` once tried every entry filed under one of
a payee's tokens, and the preview's explanation of the entries that match
nothing compared every such entry with every payee of the file: a request
from a ``read`` token could make both cost rows times entries. The matcher
now finds the entries whose text matches with token and character automata,
an import is refused before any matching when its lines could cost more than
``PURSER_IMPORT_MAX_OVERRIDE_CHECKS`` (line, entry) checks, and a file of more
than ``PURSER_IMPORT_MAX_ROWS`` rows and split lines is refused while it is
read. The QIF parser no longer rebuilds its account list per account block.

The implementation the index replaced is kept here as the oracle: the
property test runs both on random entries and lines (entry order, case,
accents and punctuation, a prefix that stops inside a word, contains,
equals, file accounts, directions, file categories, amount and date
conditions) and requires the same decision, the same near misses and the
same payee counts. The bound tests count the checks matching makes; they
fail against the replaced code.

Everything here is synthetic.
"""

import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

import purser.config
from purser import crypto, qif_import
from purser.core import csv_import as core_csv
from purser.core import import_overrides as co
from purser.core import qif as core_qif
from purser.core.ledger import normalize_payee
from purser.core.rules import (
    Candidate,
    Direction,
    MatchMode,
    Predicate,
    matches,
    text_matches,
)
from purser.ledger import LedgerError
from tests import bounds

BASE = date(2025, 3, 1)


# ---------------------------------------------------------------------------
# The oracle: the matcher as it was before #970, verbatim but for its name
# and the bounded cache it kept (#960), which changed no result.
# ---------------------------------------------------------------------------


class _OracleMatcher:
    def __init__(self, overrides: Sequence[co.Override]) -> None:
        self._overrides = tuple(overrides)
        self._needles = tuple(normalize_payee(o.text) for o in self._overrides)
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
        self._by_token: dict[str, list[int]] = {}
        for position, needle in enumerate(self._needles):
            if needle:
                self._by_token.setdefault(needle.split(" ", 1)[0], []).append(position)

    def _hits(self, haystack: str) -> tuple[int, ...]:
        positions = sorted(
            {p for token in set(haystack.split(" ")) for p in self._by_token.get(token, ())}
        )
        return tuple(
            p
            for p in positions
            if text_matches(haystack, self._needles[p], self._overrides[p].mode)
        )

    def decide(
        self,
        *,
        file_account: str,
        payee: str | None,
        amount: Decimal,
        date: date,
        file_category: str | None,
    ) -> co.Override | None:
        haystack = normalize_payee(payee or "")
        if not haystack:
            return None
        candidate = Candidate(account_id=file_account, amount=amount, date=date)
        for position in self._hits(haystack):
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
        date: date,
        file_category: str | None,
    ) -> list[tuple[co.Override, bool, bool]]:
        haystack = normalize_payee(payee or "")
        if not haystack:
            return []
        candidate = Candidate(account_id=file_account, amount=amount, date=date)
        out: list[tuple[co.Override, bool, bool]] = []
        for position in self._hits(haystack):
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


def _oracle_text_counts(override: co.Override, payees: set[str]) -> tuple[int, int, int]:
    """What ``qif_import._unmatched_detail`` counted before #970."""
    needle = normalize_payee(override.text)
    matching = sum(1 for payee in payees if text_matches(payee, needle, override.mode))
    starting = sum(1 for payee in payees if payee.startswith(needle))
    containing = sum(1 for payee in payees if needle in payee)
    return matching, starting, containing


# ---------------------------------------------------------------------------
# Equivalence
# ---------------------------------------------------------------------------

# Tokens that start, contain and equal one another, so a prefix can stop
# inside a word ("star" in "starbucks") and a contains can sit in the middle.
TOKENS = ("star", "starbucks", "market", "st", "a", "ab", "b", "1", "12", "cafe", "café")
SEPARATORS = (" ", "  ", "-", ". ", ", ", "#", "'")


@st.composite
def _text(draw: st.DrawFn, *, min_tokens: int, max_tokens: int) -> str:
    """Raw text as a person or a bank writes it: mixed case, accents and
    punctuation, which normalization folds away."""
    tokens = draw(st.lists(st.sampled_from(TOKENS), min_size=min_tokens, max_size=max_tokens))
    out = ""
    for i, token in enumerate(tokens):
        if i:
            out += draw(st.sampled_from(SEPARATORS))
        out += draw(st.sampled_from((token, token.upper(), token.title())))
    return out


AMOUNTS = st.sampled_from([Decimal(v) for v in ("-10", "-5.00", "-5", "-1", "0", "1", "5", "10")])
DAYS = st.integers(min_value=0, max_value=6).map(lambda d: BASE + timedelta(days=d))


@st.composite
def _override(draw: st.DrawFn, index: int) -> co.Override:
    text = draw(st.one_of(_text(min_tokens=1, max_tokens=3), st.sampled_from(("--", ""))))
    low, high = draw(st.one_of(st.none(), AMOUNTS)), draw(st.one_of(st.none(), AMOUNTS))
    since, until = draw(st.one_of(st.none(), DAYS)), draw(st.one_of(st.none(), DAYS))
    return co.Override(
        index=index,
        mode=draw(st.sampled_from(list(MatchMode))),
        text=text,
        category=draw(st.sampled_from(("food", "bills", "[B]"))),
        file_account=draw(st.sampled_from((None, None, "A", "B"))),
        direction=draw(st.sampled_from((None, None, Direction.DEBIT, Direction.CREDIT))),
        file_categories=draw(
            st.one_of(
                st.none(),
                st.frozensets(st.sampled_from((None, "Food", "Bills")), min_size=1),
            )
        ),
        amount_exact=draw(st.one_of(st.none(), st.none(), AMOUNTS)),
        amount_min=low,
        amount_max=high,
        effective_from=since,
        effective_to=until,
    )


@st.composite
def _overrides(draw: st.DrawFn) -> list[co.Override]:
    size = draw(st.integers(min_value=0, max_value=25))
    return [draw(_override(i)) for i in range(size)]


LINES = st.lists(
    st.tuples(
        st.sampled_from(("A", "B")),
        st.one_of(st.none(), st.just(""), st.just("--"), _text(min_tokens=1, max_tokens=5)),
        AMOUNTS,
        DAYS,
        st.sampled_from((None, "Food", "Bills", "Other")),
    ),
    max_size=30,
)


class TestSameResultAsBefore:
    @settings(max_examples=500, deadline=None)
    @given(overrides=_overrides(), lines=LINES)
    def test_decisions_near_misses_and_payee_counts_match_the_oracle(
        self, overrides: list[co.Override], lines: list[tuple[Any, ...]]
    ) -> None:
        new, old = co.Matcher(overrides), _OracleMatcher(overrides)
        for account, payee, amount, day, category in lines:
            line = {
                "file_account": account,
                "payee": payee,
                "amount": amount,
                "date": day,
                "file_category": category,
            }
            decided, expected = new.decide(**line), old.decide(**line)
            assert (decided is None) == (expected is None)
            assert decided is None or expected is None or decided.index == expected.index
            assert [(o.index, a, d) for o, a, d in new.misses(**line)] == [
                (o.index, a, d) for o, a, d in old.misses(**line)
            ]
            # The count bounds what the line consults.
            haystack = normalize_payee(payee or "")
            if haystack:
                assert new.pairs([payee]) >= len(new._hits(haystack, account))
        payees = {normalize_payee(p or "") for _, p, *_ in lines} - {""}
        counts = new.text_counts(payees, range(len(overrides)))
        assert counts == {o.index: _oracle_text_counts(o, payees) for o in overrides}

    def test_the_first_entry_in_list_order_wins(self) -> None:
        """Three entries take the same line; the index finds them in three
        different ways (contains, prefix, equals), and the first in the list
        decides, whichever."""
        texts = (("contains", "market"), ("prefix", "star"), ("equals", "star market"))
        for order in ((0, 1, 2), (2, 1, 0), (1, 2, 0)):
            entries = [
                co.Override(
                    index=i, mode=MatchMode(texts[k][0]), text=texts[k][1], category=f"c{k}"
                )
                for i, k in enumerate(order)
            ]
            decided = co.Matcher(entries).decide(
                file_account="A",
                payee="STAR-Market",
                amount=Decimal("-5.00"),
                date=BASE,
                file_category="Food",
            )
            assert decided is not None and decided.category == f"c{order[0]}"

    def test_a_prefix_stops_only_at_a_word_boundary(self) -> None:
        matcher = co.Matcher(
            [co.Override(index=0, mode=MatchMode.PREFIX, text="star", category="food")]
        )

        def decide(payee: str) -> co.Override | None:
            return matcher.decide(
                file_account="A",
                payee=payee,
                amount=Decimal("-5.00"),
                date=BASE,
                file_category="Food",
            )

        assert decide("Star Market") is not None
        assert decide("Starbucks") is None
        assert decide("Market Star") is None
        # Starbucks starts with and contains the text as characters, which
        # the explanation of an unmatched entry counts.
        assert matcher.text_counts({"starbucks", "market star"}, [0]) == {0: (0, 1, 2)}


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


@contextmanager
def _test_keys() -> Iterator[None]:
    """A fixed content-hash key, so hashing needs no database."""
    purposes = (crypto.CONTENT_HASH_PURPOSE, crypto.BLIND_INDEX_PURPOSE)
    before = {p: crypto._dek_cache.get(p) for p in purposes}
    for p in purposes:
        crypto._dek_cache[p] = (p.encode() * 32)[:32]
    try:
        yield
    finally:
        for p, key in before.items():
            if key is None:
                crypto._dek_cache.pop(p, None)
            else:
                crypto._dek_cache[p] = key


class _Checks:
    """Counts the payee and scope checks matching makes, by wrapping the
    rules functions ``core.import_overrides`` calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0

        def counted(function: Any) -> Any:
            def wrapper(*args: Any) -> Any:
                self.count += 1
                return function(*args)

            return wrapper

        monkeypatch.setattr(co, "matches", counted(matches))
        # Only the replaced matcher called text_matches per entry.
        monkeypatch.setattr(co, "text_matches", counted(text_matches), raising=False)


def _parsed(payees: Sequence[str]) -> core_qif.QifFile:
    rows = [f"D{3 + i % 20}/1'25\nT-5.00\nP{payee}\nLFood\n^\n" for i, payee in enumerate(payees)]
    return core_qif.parse("!Account\nNA\nTBank\n^\n!Type:Bank\n" + "".join(rows))


def _entries(texts: Sequence[str], **over: Any) -> co.Matcher:
    return co.Matcher(
        [
            co.Override(index=i, mode=MatchMode.CONTAINS, text=text, category="food", **over)
            for i, text in enumerate(texts)
        ]
    )


class TestBounded:
    def test_many_entries_matching_every_payee_are_refused_before_any_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The review's request: 8,000 rows under 2,000 entries whose text
        every payee matches and whose amount leaves every row out (a 241 KB
        file). It cost 16 million checks, 44 s; it is refused before the
        first, in words that name the numbers and what to do."""
        checks = _Checks(monkeypatch)
        parsed = _parsed([f"AP {i}" for i in range(8_000)])
        matcher = _entries(["ap"] * 2_000, amount_min=Decimal("1000"))
        tracemalloc.start()
        try:
            with _test_keys(), pytest.raises(LedgerError) as refused:
                qif_import._collect(parsed, {}, matcher=matcher)
            peak = tracemalloc.get_traced_memory()[1] / 2**20
        finally:
            tracemalloc.stop()
        assert checks.count == 0
        message = str(refused.value)
        assert "8,000 lines" in message and "2,000 entries" in message
        assert f"{co.MAX_PAIRS:,}" in message and "in parts" in message
        assert peak < 32, f"{peak:.0f} MiB"

    def test_entries_sharing_a_first_word_cost_nothing_for_payees_they_do_not_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """2,000 entries filed under one word, none of which matches: the
        replaced matcher tried each against every payee with that word (10
        million text checks for these 5,000 payees)."""
        checks = _Checks(monkeypatch)
        parsed = _parsed([f"AP Y {i}" for i in range(5_000)])
        matcher = _entries([f"ap x{i}" for i in range(2_000)])
        with _test_keys():
            qif_import._collect(parsed, {}, matcher=matcher)
        assert checks.count == 0

    def test_a_realistic_history_stays_well_inside_the_ceiling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """50,000 lines of one account's decades, 3,000 merchants, 50 entries
        naming some of them: at most one check per line, and a count of
        about two per line (``merchant 1`` is inside ``merchant 123``), a
        hundredth of the ceiling."""
        checks = _Checks(monkeypatch)
        payees = [f"MERCHANT {(i * 7919) % 3000} STORE #{i % 97}" for i in range(50_000)]
        matcher = co.Matcher(
            [
                co.Override(index=i, mode=MatchMode.PREFIX, text=f"merchant {i}", category="food")
                for i in range(50)
            ]
        )
        pairs = matcher.pairs(payees)
        assert pairs < co.MAX_PAIRS // 5
        with _test_keys():
            qif_import._collect(_parsed(payees), {}, matcher=matcher)
        assert checks.count <= len(payees) * 2

    def test_explaining_entries_that_match_nothing_costs_the_payees_once(self) -> None:
        """2,000 entries that match no payee of 20,000 rows: the preview's
        explanation compared each entry with every payee three times (120
        million string tests, about 9 s); it now reads each payee once."""
        parsed = _parsed([f"ACME STORE {i} MAIN ST" for i in range(20_000)])

        def explained(entries: int) -> Callable[[], dict[str, Any]]:
            matcher = _entries([f"nomatch{i}" for i in range(entries)])
            with _test_keys():
                collected = qif_import._collect(parsed, {}, matcher=matcher)
                decisions = qif_import._override_decisions(collected, matcher)
            return lambda: qif_import._override_report(collected, [], decisions, matcher)

        report = explained(2_000)()
        details = report["category_overrides_unmatched_detail"]
        assert len(details) == 2_000
        assert {(d["payees_starting_with"], d["payees_containing"]) for d in details} == {(0, 0)}
        # Against 20 such entries over the same rows (#1018: a ratio, never
        # absolute seconds). Measured: about 1x (before #970: about 100x).
        bounds.assert_like_control(
            explained(2_000), explained(20), what="2,000 unmatched entries over 20,000 rows"
        )

    def test_the_parsers_stop_past_the_line_limit(self) -> None:
        qif = "!Type:Bank\n" + "D3/1'25\nT-5.00\nPA\n^\n" * 11
        assert len(core_qif.parse(qif, max_lines=11).transactions["__default__"]) == 11
        with pytest.raises(core_qif.TooManyLines):
            core_qif.parse(qif, max_lines=10)
        csv = "Date,Payee,Amount\n" + "2025-03-01,A,-5.00\n" * 11
        assert len(core_csv.parse_csv(csv, date_format="ymd", max_lines=11).transactions) == 1
        with pytest.raises(core_qif.TooManyLines):
            core_csv.parse_csv(csv, date_format="ymd", max_lines=10)

    def test_split_lines_count_and_the_parser_stops_inside_the_row(self) -> None:
        """One row of a million split lines (9 MB): each line counts, and the
        parser stops at the first line past the limit, before the row ends.
        It once read them all (2,700,000 lines to an account: 140 s and
        5,000 MiB through the preview)."""
        split = "!Type:Bank\nD3/1'25\nT-5.00\nPA\nL--Split--\n" + "S[B]\n$-1\n" * 1_000_000
        tracemalloc.start()
        try:
            with pytest.raises(core_qif.TooManyLines):
                core_qif.parse(split + "^\n", max_lines=20_000)
            peak = tracemalloc.get_traced_memory()[1] / 2**20
        finally:
            tracemalloc.stop()
        # Measured: about 6 MiB (the 20,000 lines read).
        assert peak < 64, f"{peak:.0f} MiB"
        three = "!Type:Bank\nD3/1'25\nT-5.00\nPA\nL--Split--\n" + "SFood\n$-1\n" * 3 + "^\n"
        assert len(core_qif.parse(three, max_lines=3).transactions["__default__"][0].splits) == 3
        with pytest.raises(core_qif.TooManyLines):
            core_qif.parse(three, max_lines=2)

    def test_many_account_blocks_parse_in_linear_time(self) -> None:
        """80,000 !Account blocks and no row (2.2 MB): the parser rebuilt a
        dict of every account for each block and took 160 s."""
        blocks = "".join(f"!Account\nNAcct {i}\nTBank\n^\n" for i in range(80_000)) + "!Type:Bank\n"
        assert len(core_qif.parse(blocks).accounts) == 80_000
        # Against one account of 80,000 rows, a file of about the same size
        # (#1018: a ratio, never absolute seconds). Measured: about 1x (the
        # replaced parser: hundreds of times).
        rows = "!Account\nNAcct\nTBank\n^\n!Type:Bank\n" + "D3/1'25\nT-5.00\nPA\n^\n" * 80_000
        bounds.assert_like_control(
            lambda: core_qif.parse(blocks),
            lambda: core_qif.parse(rows),
            what="80,000 account blocks",
        )

    @settings(max_examples=300, deadline=None)
    @given(
        st.lists(
            st.sampled_from(
                [
                    "a",
                    "b",
                    " ",
                    "^",
                    "D",
                    "\n",
                    "\r",
                    "\r\n",
                    "\x0b",
                    "\x0c",
                    "\x1c",
                    "\x85",
                    "\u2028",
                ]
            )
        ).map("".join)
    )
    def test_lines_split_where_splitlines_splits(self, text: str) -> None:
        """The parser reads one line at a time instead of a list of every
        line; the non-empty lines are the ones ``str.splitlines`` gives."""
        lazy = [m.group() for m in core_qif._LINES.finditer(text) if m.group()]
        assert lazy == [line for line in text.splitlines() if line]

    def test_a_negative_ceiling_stops_startup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("PURSER_IMPORT_MAX_ROWS", "PURSER_IMPORT_MAX_OVERRIDE_CHECKS"):
            monkeypatch.setenv(name, "-1")
            with pytest.raises(ValueError, match=name.removeprefix("PURSER_").lower()):
                purser.config.Settings()
            monkeypatch.setenv(name, "0")
            purser.config.Settings()
            monkeypatch.delenv(name)

    def test_a_quicken_file_is_counted_over_the_accounts_it_imports(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A data file is read before the check: its lines are counted over
        the accounts the request imports, and the refusal says to leave
        some accounts out, which works for a data file."""
        monkeypatch.setattr(purser.config.get_settings(), "import_max_rows", 10)
        parsed = core_qif.parse(
            "!Account\nNA\nTBank\n^\n!Type:Bank\n"
            + "D3/1'25\nT-5.00\nPA\n^\n" * 6
            + "!Account\nNB\nTBank\n^\n!Type:Bank\n"
            + "D3/1'25\nT-5.00\nPA\n^\n" * 6
        )

        def check(skip: frozenset[str]) -> None:
            qif_import._parse_content(
                "", fmt="quicken", date_format="mdy", column_map=None, parsed=parsed, skip=skip
            )

        check(frozenset({"B"}))
        with pytest.raises(LedgerError) as refused:
            check(frozenset())
        detail = str(refused.value)
        assert "more than 10 rows and split lines" in detail
        assert "null in account_map" in detail and "export" not in detail


# ---------------------------------------------------------------------------
# Through the routes: 422, in words
# ---------------------------------------------------------------------------


@pytest.fixture
def checking(admin_client: TestClient) -> None:
    resp = admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert resp.status_code == 201, resp.text


def _post(client: TestClient, route: str, rows: int, overrides: int = 0) -> Any:
    content = "!Account\nNChecking\nTBank\n^\n!Type:Bank\n" + (
        "D3/1'25\nT-5.00\nPEXAMPLE GROCER\nLFood\n^\n" * rows
    )
    body: dict[str, Any] = {"content": content, "account_map": {"Checking": "assets.checking"}}
    if overrides:
        body["category_overrides"] = [
            {
                "payee": {"mode": "contains", "text": "example grocer"},
                "category": "expenses.food",
                "amount_min": "1000",
            }
        ] * overrides
    return client.post(route, json=body)


class TestRefusedInWords:
    @pytest.mark.parametrize("route", ["/import/qif/preview", "/import/qif"])
    def test_a_file_over_the_row_limit(
        self, checking: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        monkeypatch.setattr(purser.config.get_settings(), "import_max_rows", 10)
        assert _post(client, route, 10).status_code == 200
        resp = _post(client, route, 11)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "more than 10 rows and split lines" in detail
        assert "PURSER_IMPORT_MAX_ROWS" in detail and "in parts" in detail

    @pytest.mark.parametrize("route", ["/import/qif/preview", "/import/qif"])
    def test_overrides_over_the_check_ceiling(
        self, checking: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        monkeypatch.setattr(purser.config.get_settings(), "import_max_override_checks", 20)
        assert _post(client, route, 10, overrides=2).status_code == 200
        resp = _post(client, route, 10, overrides=3)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "10 lines" in detail and "3 entries" in detail and "more than 20 times" in detail
        assert "fewer entries" in detail and "in parts" in detail
        assert "PURSER_IMPORT_MAX_OVERRIDE_CHECKS" in detail
