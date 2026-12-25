"""Payee-level category overrides in the import planner (issue #812, decision
166, DESIGN §7.2).

A request's ordered ``category_overrides`` decide the category of a row, or of
a split row's line, by the file's payee before the row is written: no
reversal pair is ever needed for a correction the importer could have made.
The matching is the rules engine's own (decision 46); the first entry that
matches wins; transfers, opening balances and lines without a file category
are out of reach unless asked for; identity stays on the file's raw content,
so an override never imports a row twice and never rewrites one. QIF and CSV
share the planner, so one test pins that they agree.

Everything here is synthetic: example payees, an example card.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser.core import import_overrides as co
from purser.core import rules as core_rules
from tests.conftest import reset_db

D = Decimal

SPLITS = (Path(__file__).parent / "fixtures" / "quicken" / "split_transfers.qif").read_text()
ACCOUNT_MAP = {
    "Checking": "assets.checking",
    "Card": "liabilities.card",
    "Harbor": "assets.harbor",
}

# (day of January 2026, amount, payee, file category, file account)
Row = tuple[int, str, str, str | None, str]
ROWS: list[Row] = [
    (5, "-80.00", "Example Grocer #12", "Shopping", "Checking"),
    (6, "-40.00", "EXAMPLE GROCER 14", "Food & Dining", "Checking"),
    (7, "-25.00", "Example Grocer Online", "Groceries", "Checking"),
    (8, "-30.00", "Example Hardware", "Shopping", "Checking"),
    (9, "12.00", "Example Grocer #12", "Shopping", "Checking"),  # a refund
    (10, "-15.00", "Example Grocer Kiosk", None, "Checking"),  # no file category
    (11, "-60.00", "Example Grocer #12", "Shopping", "Card"),
    (12, "-9.00", "Bridge Toll", "Shopping", "Checking"),
]

# An opening balance and a transfer whose payee an override could match.
UNTOUCHABLE_QIF = (
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D1/2'26\nT1,000.00\nPExample Grocer\nL[Checking]\n^\n"
    "D1/20'26\nT-200.00\nPExample Grocer Gift Card\nL[Harbor]\n^\n"
    "D1/21'26\nT-18.00\nPExample Grocer #12\nLShopping\n^\n"
    "!Account\nNHarbor\nTBank\n^\n!Type:Bank\n"
    "D1/20'26\nT200.00\nPExample Grocer Gift Card\nL[Checking]\n^\n"
)


def _qif(rows: list[Row]) -> str:
    out = []
    for account in dict.fromkeys(row[4] for row in rows):
        out.append(f"!Account\nN{account}\nTBank\n^\n!Type:Bank\n")
        for day, amount, payee, category, owner in rows:
            if owner == account:
                line = f"L{category}\n" if category else ""
                out.append(f"D1/{day}'26\nT{amount}\nP{payee}\n{line}^\n")
    return "".join(out)


def _csv(rows: list[Row]) -> str:
    lines = [
        f"2026-01-{day:02d},{payee},{amount},{category or ''},{account}"
        for day, amount, payee, category, account in rows
    ]
    return "Date,Payee,Amount,Category,Account\n" + "".join(f"{line}\n" for line in lines)


def _grocer(**over: Any) -> dict[str, Any]:
    return {
        "payee": {"mode": "contains", "text": "example grocer"},
        "category": "expenses.food.groceries",
        **over,
    }


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Example Card", "credit_card", "liabilities.card"),
        ("Harbor", "savings", "assets.harbor"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _body(content: str, overrides: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"content": content, "account_map": ACCOUNT_MAP}
    if overrides is not None:
        body["category_overrides"] = overrides
    return body


def _commit(
    client: TestClient,
    content: str,
    overrides: list[dict[str, Any]] | None = None,
    *,
    fmt: str = "qif",
) -> dict[str, Any]:
    resp = client.post(f"/import/{fmt}", json=_body(content, overrides))
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    return result


def _preview(
    client: TestClient,
    content: str,
    overrides: list[dict[str, Any]] | None = None,
    *,
    fmt: str = "qif",
) -> dict[str, Any]:
    resp = client.post(f"/import/{fmt}/preview", json=_body(content, overrides))
    assert resp.status_code == 200, resp.text
    preview: dict[str, Any] = resp.json()
    return preview


def _money(value: str) -> str:
    return str(D(value).quantize(D("0.01")))


def _categories(client: TestClient) -> dict[tuple[str, str], str | None]:
    """(payee, amount) -> category path, over every non-transfer row."""
    out: dict[tuple[str, str], str | None] = {}
    for account in ACCOUNT_MAP.values():
        page = client.get("/transactions", params={"account": account, "limit": 100}).json()
        for row in page["items"]:
            if not row["is_transfer"]:
                out[(row["payee"], _money(row["amount"]))] = row["category_path"]
    return out


def _ledger(engine: Engine) -> dict[str, tuple[int, Decimal]]:
    """Category path -> (legs, total in the account's sign) over live rows."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path::text, COUNT(*), -SUM(p.amount) FROM postings p"
                " JOIN accounts a ON a.id = p.account_id"
                " JOIN transactions t ON t.id = p.transaction_id"
                " WHERE a.is_virtual AND t.status <> 'void' GROUP BY a.path"
            )
        ).all()
    return {path: (int(n), D(total)) for path, n, total in rows}


def _row_state(engine: Engine) -> list[tuple[str, str, str, str]]:
    """Every posting of every row, by the row's identity: what a re-import
    must leave exactly as it is."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT t.content_hash, t.status, a.path::text, p.amount::text"
                " FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                " JOIN accounts a ON a.id = p.account_id ORDER BY 1, 3, 4"
            )
        ).all()
    return [(h, s, path, amount) for h, s, path, amount in rows]


def _audits(engine: Engine, action: str) -> list[dict[str, Any]]:
    from purser.models import AuditLog

    with Session(engine) as s:
        rows = s.execute(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at)
        ).scalars()
        return [row.before_after["after"] for row in rows if row.before_after]


def _report(result: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {entry["index"]: entry for entry in result["category_overrides"]}


# ---------------------------------------------------------------------------
# The matcher (pure)
# ---------------------------------------------------------------------------


def _override(index: int, mode: str, text_: str, **over: Any) -> co.Override:
    return co.Override(
        index=index,
        mode=core_rules.MatchMode(mode),
        text=text_,
        category=over.pop("category", "expenses.food.groceries"),
        **over,
    )


def _decide(
    matcher: co.Matcher,
    payee: str | None,
    *,
    amount: str = "-10.00",
    account: str = "Checking",
    category: str | None = "Shopping",
) -> int | None:
    found = matcher.decide(
        file_account=account,
        payee=payee,
        amount=D(amount),
        date=date(2026, 1, 5),
        file_category=category,
    )
    return None if found is None else found.index


class TestMatcher:
    def test_payee_text_matches_as_a_rule_does(self) -> None:
        """Normalized, and on token boundaries (decision 46): the same
        answers ``core.rules.text_matches`` gives a rule."""
        matcher = co.Matcher(
            [
                _override(0, "contains", "ridge"),
                _override(1, "prefix", "star"),
                _override(2, "equals", "Example Grocer #12"),
                _override(3, "contains", "Grocer"),
            ]
        )
        assert _decide(matcher, "Bridge Toll") is None
        assert _decide(matcher, "Mountain Ridge Cafe") == 0
        assert _decide(matcher, "STAR MARKET 0042") == 1
        assert _decide(matcher, "Starlight Diner") is None
        assert _decide(matcher, "example grocer 12") == 2
        assert _decide(matcher, "EXAMPLE GROCER 14") == 3
        assert _decide(matcher, None) is None
        assert _decide(matcher, "") is None

    def test_the_first_entry_in_list_order_wins(self) -> None:
        narrow = _override(0, "contains", "example grocer", file_categories=frozenset({"Shopping"}))
        wide = _override(1, "contains", "example grocer", category="expenses.food.other")
        assert _decide(co.Matcher([narrow, wide]), "Example Grocer", category="Shopping") == 0
        assert _decide(co.Matcher([narrow, wide]), "Example Grocer", category="Dining") == 1
        # The other way round the wide one shadows the narrow one entirely.
        swapped = co.Matcher([_override(0, "contains", "example grocer"), narrow])
        assert _decide(swapped, "Example Grocer", category="Shopping") == 0

    def test_file_account_and_direction_narrow_it(self) -> None:
        matcher = co.Matcher(
            [
                _override(0, "contains", "grocer", file_account="Card"),
                _override(1, "contains", "grocer", direction=core_rules.Direction.DEBIT),
            ]
        )
        assert _decide(matcher, "Example Grocer", account="Card") == 0
        assert _decide(matcher, "Example Grocer", account="Checking") == 1
        assert _decide(matcher, "Example Grocer", account="Checking", amount="12.00") is None

    def test_a_line_without_a_file_category_must_be_asked_for(self) -> None:
        every = _override(0, "contains", "grocer")
        named = _override(0, "contains", "grocer", file_categories=frozenset({"Shopping"}))
        asked = _override(0, "contains", "grocer", file_categories=frozenset({None}))
        assert _decide(co.Matcher([every]), "Example Grocer", category=None) is None
        assert _decide(co.Matcher([named]), "Example Grocer", category=None) is None
        assert _decide(co.Matcher([asked]), "Example Grocer", category=None) == 0
        assert _decide(co.Matcher([asked]), "Example Grocer", category="Shopping") is None

    _WORDS = ("star", "market", "ridge", "bridge", "toll", "example", "grocer", "a", "12")
    _text = st.lists(st.sampled_from(_WORDS), min_size=0, max_size=4).map(" ".join)
    _payee = st.builds(
        lambda words, sep, upper: sep.join(w.upper() if upper else w for w in words),
        st.lists(st.sampled_from(_WORDS), min_size=0, max_size=5),
        st.sampled_from([" ", "  ", " #", "-", ", "]),
        st.booleans(),
    )
    _file_category = st.sampled_from(["Shopping", "Dining", None])
    _entry = st.fixed_dictionaries(
        {
            "mode": st.sampled_from(list(core_rules.MatchMode)),
            "text": _text,
            "file_account": st.sampled_from([None, "Checking", "Card"]),
            "direction": st.sampled_from([None, *core_rules.Direction]),
            "file_categories": st.one_of(
                st.none(), st.frozensets(_file_category, min_size=1, max_size=3)
            ),
            # Issue #892: the rules engine's amount and date fields.
            "amount_exact": st.sampled_from([None, D("-10.00"), D("10.00")]),
            "amount_min": st.sampled_from([None, D("-20.00"), D("0.00")]),
            "amount_max": st.sampled_from([None, D("-5.00"), D("20.00")]),
            "effective_from": st.sampled_from([None, date(2026, 1, 5), date(2026, 1, 6)]),
            "effective_to": st.sampled_from([None, date(2026, 1, 4), date(2026, 1, 5)]),
        }
    )

    @settings(max_examples=400, deadline=None)
    @given(
        entries=st.lists(_entry, max_size=8),
        payee=_payee,
        account=st.sampled_from(["Checking", "Card"]),
        amount=st.sampled_from([D("-10.00"), D("10.00")]),
        file_category=_file_category,
    )
    def test_the_index_answers_exactly_as_a_scan_with_the_rules_engine(
        self,
        entries: list[dict[str, Any]],
        payee: str,
        account: str,
        amount: Decimal,
        file_category: str | None,
    ) -> None:
        """The index only skips entries that cannot match: for any list and
        any line the answer is the first entry a rule with the same payee
        test, account, direction, amount and dates would match, and whose
        file-category condition holds."""
        overrides = [
            co.Override(index=i, category="expenses.x", **entry) for i, entry in enumerate(entries)
        ]
        when = date(2026, 1, 5)
        expected = None
        for o in overrides:
            predicate = core_rules.Predicate(
                account_ids=None if o.file_account is None else frozenset({o.file_account}),
                match_field=core_rules.MatchField.PAYEE,
                match_mode=o.mode,
                match_text=o.text,
                direction=o.direction,
                amount_exact=o.amount_exact,
                amount_min=o.amount_min,
                amount_max=o.amount_max,
                effective_from=o.effective_from,
                effective_to=o.effective_to,
            )
            candidate = core_rules.Candidate(
                account_id=account, amount=amount, date=when, payee=payee
            )
            if core_rules.matches(predicate, candidate) and o.takes(file_category):
                expected = o.index
                break
        found = co.Matcher(overrides).decide(
            file_account=account,
            payee=payee,
            amount=amount,
            date=when,
            file_category=file_category,
        )
        assert (None if found is None else found.index) == expected


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


class TestOverrides:
    def test_an_override_decides_the_category_before_the_row_is_written(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        result = _commit(
            client, _qif(ROWS), [_grocer(file_categories=["Shopping", "Food & Dining"])]
        )
        assert result["imported"] == len(ROWS)
        assert "expenses.food.groceries" in result["categories_created"]
        got = _categories(client)
        assert got[("Example Grocer #12", "-80.00")] == "expenses.food.groceries"
        assert got[("EXAMPLE GROCER 14", "-40.00")] == "expenses.food.groceries"
        assert got[("Example Grocer #12", "12.00")] == "expenses.food.groceries"
        assert got[("Example Grocer #12", "-60.00")] == "expenses.food.groceries"
        # Not under a named file category, another payee, no file category.
        assert got[("Example Grocer Online", "-25.00")] == "expenses.groceries"
        assert got[("Example Hardware", "-30.00")] == "expenses.shopping"
        assert got[("Bridge Toll", "-9.00")] == "expenses.shopping"
        assert got[("Example Grocer Kiosk", "-15.00")] == "expenses.uncategorized"
        # Born right: one row per file row, nothing reversed or replaced.
        with migrated_engine.connect() as conn:
            total, corrections = conn.execute(
                text("SELECT COUNT(*), COUNT(reverses_id) FROM transactions")
            ).one()
        assert (total, corrections) == (len(ROWS), 0)

    def test_order_the_first_match_wins(self, seeded: None, client: TestClient) -> None:
        narrow = _grocer(file_categories=["Shopping"])
        wide = _grocer(category="expenses.food.other")
        preview = _preview(client, _qif(ROWS), [narrow, wide])
        report = _report(preview)
        assert (report[0]["rows"], report[1]["rows"]) == (3, 2)
        assert preview["category_overrides_unmatched"] == []
        # Swapped, the wide entry takes every line and the narrow one none.
        swapped = _preview(client, _qif(ROWS), [wide, narrow])
        report = _report(swapped)
        assert (report[0]["rows"], report[1]["rows"]) == (5, 0)
        assert swapped["category_overrides_unmatched"] == [1]

        _commit(client, _qif(ROWS), [narrow, wide])
        got = _categories(client)
        assert got[("Example Grocer #12", "-80.00")] == "expenses.food.groceries"
        assert got[("EXAMPLE GROCER 14", "-40.00")] == "expenses.food.other"
        assert got[("Example Grocer Online", "-25.00")] == "expenses.food.other"

    def test_file_account_limits_an_override_to_one_file_account(
        self, seeded: None, client: TestClient
    ) -> None:
        result = _commit(client, _qif(ROWS), [_grocer(file_account="Card")])
        assert _report(result)[0]["rows"] == 1
        got = _categories(client)
        assert got[("Example Grocer #12", "-60.00")] == "expenses.food.groceries"
        assert got[("Example Grocer #12", "-80.00")] == "expenses.shopping"

    def test_direction_tells_a_refund_from_a_purchase(
        self, seeded: None, client: TestClient
    ) -> None:
        refunds = _grocer(direction="credit", category="expenses.food.refunds")
        result = _commit(client, _qif(ROWS), [refunds])
        entry = _report(result)[0]
        assert (entry["rows"], entry["amount"]) == (1, "12.00")
        got = _categories(client)
        assert got[("Example Grocer #12", "12.00")] == "expenses.food.refunds"
        assert got[("Example Grocer #12", "-80.00")] == "expenses.shopping"

    def test_file_categories_take_only_the_named_ones_and_null_asks_for_the_uncategorized(
        self, seeded: None, client: TestClient
    ) -> None:
        result = _commit(
            client,
            _qif(ROWS),
            [
                _grocer(file_categories=["Food & Dining"]),
                _grocer(file_categories=[None], category="expenses.food.other"),
            ],
        )
        report = _report(result)
        assert report[0]["from_categories"] == [
            {"file_category": "Food & Dining", "lines": 1, "amount": "-40.00"}
        ]
        assert report[1]["from_categories"] == [
            {"file_category": None, "lines": 1, "amount": "-15.00"}
        ]
        got = _categories(client)
        assert got[("EXAMPLE GROCER 14", "-40.00")] == "expenses.food.groceries"
        assert got[("Example Grocer Kiosk", "-15.00")] == "expenses.food.other"
        assert got[("Example Grocer #12", "-80.00")] == "expenses.shopping"

    def test_an_uncategorized_row_still_follows_the_payees_history(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A row the file left without a category is not the override's (no
        ``null``), so it goes where such rows always went: the payee's usual
        category, which is now the one the override gave the payee's other
        rows. It is not counted as decided, and carries no override mark."""
        rows: list[Row] = [
            (5, "-80.00", "Example Grocer #12", "Shopping", "Checking"),
            (6, "-20.00", "Example Grocer #12", "Shopping", "Checking"),
            (7, "-15.00", "Example Grocer #12", None, "Checking"),
        ]
        result = _commit(client, _qif(rows), [_grocer()])
        entry = _report(result)[0]
        assert (entry["rows"], entry["amount"]) == (2, "-100.00")
        assert _categories(client)[("Example Grocer #12", "-15.00")] == "expenses.food.groceries"
        assert len(_audits(migrated_engine, "transaction.import_override")) == 2

    def test_a_split_paycheck_with_one_overridden_line_keeps_its_other_lines(
        self, seeded: None, client: TestClient
    ) -> None:
        """The line's own file category and its own sign are what the
        conditions test; the salary line, the transfer line carved out to
        savings and both balances are what they are without the override."""
        withholding = {
            "payee": {"mode": "prefix", "text": "synthetic employer"},
            "file_categories": ["Taxes:Federal"],
            "direction": "debit",
            "category": "expenses.taxes.withholding",
            "note": "payroll tax is withholding",
        }
        result = _commit(client, SPLITS, [withholding])
        entry = _report(result)[0]
        assert (entry["rows"], entry["lines"], entry["amount"]) == (1, 1, "-500.00")
        assert result["split_transfers"] == 1 and result["transfers_created"] == 1

        page = client.get("/transactions", params={"account": "assets.checking"}).json()
        (paycheck,) = [r for r in page["items"] if r["payee"] == "Synthetic Employer Payroll"]
        detail = client.get(f"/transactions/{paycheck['id']}").json()
        legs = {
            p["account_path"]: D(p["amount"])
            for p in detail["postings"]
            if not p["account_path"].startswith("assets.")
        }
        assert legs == {
            "income.salary": D("-3200.00"),
            "expenses.taxes.withholding": D("500.00"),
        }
        accounts = client.get("/accounts", params={"include_balances": True}).json()
        balances = {a["path"]: D(a["balance"]) for a in accounts}
        assert balances["assets.checking"] == D("2020.00")
        assert balances["assets.harbor"] == D("500.00")

    def test_transfers_and_opening_balances_are_out_of_reach(
        self, seeded: None, client: TestClient
    ) -> None:
        """An override whose payee is on a transfer and on an opening balance,
        with every condition open: neither is touched, nor counted."""
        everything = _grocer(file_categories=["Shopping", None])
        preview = _preview(client, UNTOUCHABLE_QIF, [everything])
        entry = _report(preview)[0]
        assert (entry["rows"], entry["lines"], entry["amount"]) == (1, 1, "-18.00")
        result = _commit(client, UNTOUCHABLE_QIF, [everything])
        assert result["opening_balances"] == 1 and result["transfers_created"] == 1
        page = client.get("/transactions", params={"account": "assets.checking"}).json()
        by_amount = {_money(r["amount"]): r for r in page["items"]}
        assert by_amount["1000.00"]["category_path"] == "equity.opening_balances"
        assert by_amount["-200.00"]["is_transfer"] is True
        assert by_amount["-18.00"]["category_path"] == "expenses.food.groceries"

    def test_a_placeholder_line_is_untouched_unless_null_asks_for_it(
        self, seeded: None, client: TestClient
    ) -> None:
        """The pharmacy split leaves 15.00 unexplained: that remainder goes to
        the uncategorized placeholder, and only ``null`` reaches it."""
        pharmacy = {
            "payee": {"mode": "contains", "text": "synthetic pharmacy"},
            "category": "expenses.health.pharmacy",
        }
        preview = _preview(client, SPLITS, [pharmacy])
        assert _report(preview)[0]["from_categories"] == [
            {"file_category": "Health", "lines": 1, "amount": "-45.00"}
        ]
        asked = _preview(client, SPLITS, [{**pharmacy, "file_categories": [None]}])
        assert _report(asked)[0]["from_categories"] == [
            {"file_category": None, "lines": 1, "amount": "-15.00"}
        ]

    def test_reimporting_with_other_overrides_creates_nothing_and_rewrites_nothing(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        content = _qif(ROWS)
        _commit(client, content, [_grocer(file_categories=["Shopping"])])
        before = _row_state(migrated_engine)
        marks = len(_audits(migrated_engine, "transaction.import_override"))

        other = [_grocer(category="expenses.food.other"), _grocer(file_categories=[None])]
        preview = _preview(client, content, other)
        entry = _report(preview)[0]
        # Five rows match the first entry; all five already exist.
        assert (entry["rows"], entry["lines"], entry["amount"]) == (0, 0, "0")
        assert entry["already_imported"] == 5
        assert _report(preview)[1]["already_imported"] == 1
        assert preview["category_overrides_unmatched"] == []
        assert sum(a["counts"]["would_import"] for a in preview["accounts"]) == 0

        result = _commit(client, content, other)
        assert result["imported"] == 0 and result["skipped"] == len(ROWS)
        assert result["category_overrides"] == preview["category_overrides"]
        assert _row_state(migrated_engine) == before
        assert len(_audits(migrated_engine, "transaction.import_override")) == marks
        # No overrides at all dedups the same way: identity is the file's content.
        assert _commit(client, content)["imported"] == 0

    def test_a_cutoff_row_is_counted_apart(self, seeded: None, client: TestClient) -> None:
        body = _body(_qif(ROWS), [_grocer()])
        body["account_options"] = {"Checking": {"cutoff": "2026-01-06"}}
        preview = client.post("/import/qif/preview", json=body).json()
        entry = _report(preview)[0]
        # Checking keeps the 5th; the Card row has no cutoff.
        assert (entry["rows"], entry["skipped_cutoff"], entry["already_imported"]) == (2, 3, 0)

    def test_preview_numbers_equal_what_the_commit_does(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        content = _qif(ROWS)
        overrides = [
            _grocer(file_categories=["Shopping"]),
            {
                "payee": {"mode": "equals", "text": "example hardware"},
                "category": "expenses.home.repairs",
            },
            {"payee": {"mode": "contains", "text": "ridge"}, "category": "expenses.travel"},
        ]
        preview = _preview(client, content, overrides)
        assert preview["category_overrides_unmatched"] == [2]  # "ridge" is not in "Bridge"
        shopping = next(r for r in preview["category_summary"] if r["file_category"] == "Shopping")
        assert shopping == {
            "file_category": "Shopping",
            "before": {"lines": 5, "amount": "-167.00"},
            "after": {"lines": 1, "amount": "-9.00"},
            "moved": [
                {"category": "expenses.food.groceries", "lines": 3, "amount": "-128.00"},
                {"category": "expenses.home.repairs", "lines": 1, "amount": "-30.00"},
            ],
        }
        untouched = [r for r in preview["category_summary"] if r["file_category"] != "Shopping"]
        assert [r["file_category"] for r in untouched] == ["Food & Dining", "Groceries", None]
        assert all(r["before"] == r["after"] and r["moved"] == [] for r in untouched)

        result = _commit(client, content, overrides)
        assert result["category_overrides"] == preview["category_overrides"]
        assert result["category_overrides_unmatched"] == [2]
        ledger = _ledger(migrated_engine)
        for entry in preview["category_overrides"]:
            if entry["rows"]:
                assert ledger[entry["category"]] == (entry["lines"], D(entry["amount"]))
        assert ledger["expenses.shopping"] == (1, D("-9.00"))
        assert "expenses.travel" not in ledger

    def test_qif_and_csv_honour_overrides_identically(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        overrides = [
            _grocer(file_categories=["Shopping", None], file_account="Checking"),
            _grocer(direction="debit", category="expenses.food.other"),
        ]
        qif_preview = _preview(client, _qif(ROWS), overrides)
        csv_preview = _preview(client, _csv(ROWS), overrides, fmt="csv")
        for key in ("category_overrides", "category_overrides_unmatched", "category_summary"):
            assert csv_preview[key] == qif_preview[key]

        result = _commit(client, _csv(ROWS), overrides, fmt="csv")
        assert result["category_overrides"] == qif_preview["category_overrides"]
        by_csv = _categories(client)
        # The same file as QIF is the same history: nothing new, nothing changed.
        again = _commit(client, _qif(ROWS), overrides)
        assert again["imported"] == 0
        assert _categories(client) == by_csv
        assert by_csv[("Example Grocer Kiosk", "-15.00")] == "expenses.food.groceries"
        assert by_csv[("Example Grocer #12", "-60.00")] == "expenses.food.other"

    def test_the_audit_trail_names_the_override_per_batch_and_per_row(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        overrides = [
            _grocer(file_categories=["Shopping"], note="the card statement says groceries"),
            {"payee": {"mode": "contains", "text": "ridge"}, "category": "expenses.travel"},
        ]
        _commit(client, _qif(ROWS), overrides)
        (batch,) = _audits(migrated_engine, "qif.import")
        assert batch["category_overrides_given"] == 2
        assert batch["category_overrides_unmatched"] == [1]
        (decided,) = batch["category_overrides"]  # only the one that decided rows
        assert decided["index"] == 0 and decided["rows"] == 3
        assert decided["payee"] == {"mode": "contains", "text": "example grocer"}
        assert decided["file_categories"] == ["Shopping"]
        assert decided["note"] == "the card statement says groceries"

        rows = _audits(migrated_engine, "transaction.import_override")
        assert len(rows) == 3
        for row in rows:
            assert row["source"] == "import_override" and row["stage"] == "import"
            assert row["format"] == "qif"
            assert row["category"] == "expenses.food.groceries"
            assert row["file_category"] == "Shopping"
            assert row["override"]["index"] == 0
            assert row["override"]["payee"] == {"mode": "contains", "text": "example grocer"}
            assert row["override"]["note"] == "the card statement says groceries"

    def test_a_split_rows_audit_names_each_overridden_line(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        grocer = {
            "payee": {"mode": "contains", "text": "synthetic grocer"},
            "file_categories": ["Household"],
            "category": "expenses.home.supplies",
        }
        _commit(client, SPLITS, [grocer])
        (row,) = _audits(migrated_engine, "transaction.import_override")
        (line,) = row["lines"]
        assert (line["line"], line["file_category"]) == (1, "Household")
        assert line["category"] == "expenses.home.supplies"
        assert line["override"]["index"] == 0

    def test_an_override_is_the_persons_decision_not_automation(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A rule's apply-history replaces categories automation chose without
        being asked (decision 46). An overridden row is not one of those: it
        carries no ``transaction.categorize`` audit row, like any row that
        kept its file's category."""
        from purser import hand_entries
        from purser.models import Transaction

        _commit(client, _qif(ROWS), [_grocer()])
        with Session(migrated_engine) as s:
            rows = list(s.execute(select(Transaction)).scalars())
            assert hand_entries.set_by_automation(s, rows) == set()

    def test_the_preview_writes_nothing_and_echoes_no_payee(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/import/qif/preview",
            json=_body(_qif(ROWS), [_grocer(note="never shown")]),
        )
        assert resp.status_code == 200, resp.text
        # Overrides are named by position: the preview stays free of payees.
        lowered = resp.text.casefold()
        assert "example grocer" not in lowered and "never shown" not in lowered
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one() == 0
            created = conn.execute(
                text("SELECT COUNT(*) FROM accounts WHERE path <@ 'expenses.food'")
            ).scalar_one()
        assert created == 0


class TestRefusals:
    @pytest.mark.parametrize(
        ("override", "message"),
        [
            # An [account] target names a file account (#855), not a Purser path.
            (_grocer(category="[assets.harbor]"), "names no account of the file"),
            (_grocer(category="[]"), "is not an [account] target"),
            (_grocer(category="assets.harbor"), "is an account, not a category"),
            (_grocer(category="savings.goals"), "only under income or expenses"),
            (_grocer(category="expenses..food"), "category_overrides[0]"),
            (_grocer(category="income.opening_balances.x y"), "category_overrides[0]"),
            (_grocer(file_categories=[]), "file_categories is empty"),
            (
                {"payee": {"mode": "contains", "text": "#*!"}, "category": "expenses.food"},
                "no letter or digit to match",
            ),
        ],
    )
    def test_a_bad_override_is_refused_in_preview_and_commit_alike(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        override: dict[str, Any],
        message: str,
    ) -> None:
        for route in ("/import/qif/preview", "/import/qif", "/import/csv"):
            content = _csv(ROWS) if route.endswith("csv") else _qif(ROWS)
            resp = client.post(route, json=_body(content, [override]))
            assert resp.status_code == 422, (route, resp.text)
            assert message in resp.json()["detail"], (route, resp.text)
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one() == 0

    def test_a_system_account_is_never_a_target(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import ledger

        with Session(migrated_engine) as s:
            path = ledger.securities_account(s).path
            s.commit()
        resp = client.post("/import/qif/preview", json=_body(_qif(ROWS), [_grocer(category=path)]))
        assert resp.status_code == 422, resp.text
        assert "category_overrides[0]" in resp.json()["detail"]
        assert "system account" in resp.json()["detail"]

    @pytest.mark.parametrize(
        "override",
        [
            {**_grocer(), "file_category": "Shopping"},  # a misspelled condition
            {"payee": {"mode": "regex", "text": "x"}, "category": "expenses.food"},
            {"payee": {"mode": "contains", "text": "x", "field": "memo"}, "category": "expenses.x"},
            {"payee": {"mode": "contains", "text": ""}, "category": "expenses.food"},
            {**_grocer(), "direction": "out"},
        ],
    )
    def test_a_misspelled_or_unknown_field_is_refused_never_ignored(
        self, seeded: None, client: TestClient, override: dict[str, Any]
    ) -> None:
        resp = client.post("/import/qif/preview", json=_body(_qif(ROWS), [override]))
        assert resp.status_code == 422, resp.text

    def test_more_than_two_thousand_overrides_are_refused_with_the_limit(
        self, seeded: None, client: TestClient
    ) -> None:
        overrides = [
            {
                "payee": {"mode": "equals", "text": f"example payee {n}"},
                "category": "expenses.food.groceries",
            }
            for n in range(co.MAX_OVERRIDES + 1)
        ]
        for route in ("/import/qif/preview", "/import/qif"):
            resp = client.post(route, json=_body(_qif(ROWS), overrides))
            assert resp.status_code == 422, resp.text
            assert resp.json()["detail"] == (
                "category_overrides takes at most 2,000 entries; this request has 2,001"
            )
        # Exactly the limit is accepted; the last entry is the one that matches.
        overrides = [*overrides[: co.MAX_OVERRIDES - 1], _grocer()]
        preview = _preview(client, _qif(ROWS), overrides)
        assert _report(preview)[co.MAX_OVERRIDES - 1]["rows"] == 5
        assert len(preview["category_overrides_unmatched"]) == co.MAX_OVERRIDES - 1


# ---------------------------------------------------------------------------
# Guardrail 3: import stays idempotent under any overrides
# ---------------------------------------------------------------------------

_POOL = [
    _override(0, "contains", "example grocer"),
    _override(0, "contains", "example grocer", file_categories=frozenset({"Shopping"})),
    _override(0, "contains", "example grocer", file_categories=frozenset({None})),
    _override(0, "prefix", "example", category="expenses.misc", file_account="Card"),
    _override(0, "equals", "bridge toll", category="expenses.travel.tolls"),
    _override(0, "contains", "grocer", direction=core_rules.Direction.CREDIT),
    _override(0, "contains", "synthetic", category="expenses.misc"),
    _override(
        0,
        "contains",
        "synthetic employer",
        category="income.wages",
        file_categories=frozenset({"Salary", None}),
    ),
]
_POOL += [
    # Issue #892: amount and dates.
    _override(0, "contains", "example grocer", amount_max=D("-30.00"), category="expenses.big"),
    _override(0, "contains", "example grocer", effective_from=date(2026, 1, 8)),
]
_lists = st.lists(st.sampled_from(_POOL), max_size=5)


class TestIdempotencyProperty:
    @settings(max_examples=12, deadline=None)
    @given(first=_lists, second=_lists, fmt=st.sampled_from(["qif", "csv"]))
    def test_overrides_never_change_identity_or_rewrite_a_row(
        self, migrated_engine: Engine, first: list[co.Override], second: list[co.Override], fmt: str
    ) -> None:
        """Import with one list, then with another, then with none: the
        second and third runs create nothing and change nothing, and the
        commit's report is the preview's. Splits ride along in QIF."""
        from purser import ledger as ls
        from purser import qif_import
        from purser.db import get_sessionmaker

        content = (
            _qif(ROWS) + SPLITS.split("!Clear:AutoSwitch\n")[1] if fmt == "qif" else _csv(ROWS)
        )
        reset_db(migrated_engine)
        with get_sessionmaker()() as s:
            for name, type_, path in [
                ("Checking", "checking", "assets.checking"),
                ("Example Card", "credit_card", "liabilities.card"),
                ("Harbor", "savings", "assets.harbor"),
            ]:
                ls.create_account(s, name=name, type_=type_, path=path, actor_token_id=None)
            s.commit()

            def run(overrides: list[co.Override]) -> dict[str, Any]:
                previewed = qif_import.preview(
                    s, content, account_map=ACCOUNT_MAP, category_overrides=overrides, fmt=fmt
                )
                result = qif_import.import_qif(
                    s,
                    content=content,
                    account_map=ACCOUNT_MAP,
                    category_overrides=overrides,
                    fmt=fmt,
                    token=None,
                )
                s.commit()
                if overrides:
                    assert result["category_overrides"] == previewed["category_overrides"]
                return result

            created = run(first)
            assert created["imported"] > 0
            state = _row_state(migrated_engine)
            for overrides in (second, []):
                again = run(overrides)
                assert again["imported"] == 0 and again["transfers_created"] == 0
                assert _row_state(migrated_engine) == state


# ---------------------------------------------------------------------------
# #892: an override limited by amount or by date
# ---------------------------------------------------------------------------

# (date, amount, payee, file category or None, file account, split lines or
# None): split lines are (file category or None, amount).
Dated = tuple[date, str, str, str | None, str, list[tuple[str | None, str]] | None]

EMPLOYER = "Example Employer"
PAYROLL: list[Dated] = [
    (date(2026, 1, 2), "2500.00", EMPLOYER, "Salary", "Checking", None),
    (date(2026, 1, 20), "45.00", EMPLOYER, "Salary", "Checking", None),  # reimbursement
    (date(2026, 2, 2), "2500.00", EMPLOYER, "Salary", "Checking", None),
    (date(2026, 2, 20), "60.00", EMPLOYER, "Salary", "Checking", None),  # reimbursement
    (date(2026, 3, 2), "2500.00", EMPLOYER, "Salary", "Checking", None),
]
# Paycheck splits whose no-category line is a rounding plug before October
# 2024 and a retirement contribution from then on.
PAYCHECKS: list[Dated] = [
    (when, total, EMPLOYER, None, "Checking", [("Salary", "2000.00"), (None, line)])
    for when, total, line in [
        (date(2023, 3, 15), "1995.00", "-5.00"),
        (date(2023, 9, 15), "1995.00", "-5.00"),
        (date(2024, 10, 15), "1400.00", "-600.00"),
        (date(2024, 11, 15), "1400.00", "-600.00"),
    ]
]
DATED_MAP = {**ACCOUNT_MAP, "Retirement": "assets.retirement"}


def _qif_dated(rows: list[Dated], *, accounts: tuple[str, ...] = ()) -> str:
    out = []
    for account in dict.fromkeys([*(row[4] for row in rows), *accounts]):
        kind = "CCard" if account == "Card" else "Bank"
        out.append(f"!Account\nN{account}\nT{kind}\n^\n!Type:{kind}\n")
        for when, amount, payee, category, owner, lines in rows:
            if owner != account:
                continue
            out.append(f"D{when.month}/{when.day}'{when.year % 100:02d}\nT{amount}\nP{payee}\n")
            if lines is not None:
                out.append("L--Split--\n")
                out.extend(f"S{c or ''}\n${a}\n" for c, a in lines)
            elif category:
                out.append(f"L{category}\n")
            out.append("^\n")
    return "".join(out)


def _csv_dated(rows: list[Dated]) -> str:
    assert all(row[5] is None for row in rows), "CSV rows here are flat"
    lines = [
        f"{when.isoformat()},{payee},{amount},{category or ''},{account}"
        for when, amount, payee, category, account, _ in rows
    ]
    return "Date,Payee,Amount,Category,Account\n" + "".join(f"{line}\n" for line in lines)


@pytest.fixture
def seeded_more(admin_client: TestClient) -> None:
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Example Card", "credit_card", "liabilities.card"),
        ("Harbor", "savings", "assets.harbor"),
        ("Retirement", "savings", "assets.retirement"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _post(
    client: TestClient,
    content: str,
    overrides: list[dict[str, Any]],
    *,
    fmt: str = "qif",
    preview: bool = False,
) -> dict[str, Any]:
    route = f"/import/{fmt}/preview" if preview else f"/import/{fmt}"
    resp = client.post(
        route,
        json={"content": content, "account_map": DATED_MAP, "category_overrides": overrides},
    )
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    return result


def _employer(**over: Any) -> dict[str, Any]:
    return {"payee": {"mode": "equals", "text": EMPLOYER}, "category": "income.wages", **over}


class TestAmountAndDates:
    def test_the_matcher_reads_amount_and_dates_as_a_rule_does(self) -> None:
        exact = _override(0, "contains", "grocer", amount_exact=D("-10.00"))
        ranged = _override(0, "contains", "grocer", amount_min=D("-50.00"), amount_max=D("-20.00"))
        dated = _override(
            0,
            "contains",
            "grocer",
            effective_from=date(2026, 1, 5),
            effective_to=date(2026, 1, 5),
        )
        assert _decide(co.Matcher([exact]), "Example Grocer") == 0
        assert _decide(co.Matcher([exact]), "Example Grocer", amount="10.00") is None
        assert _decide(co.Matcher([ranged]), "Example Grocer", amount="-20.00") == 0
        assert _decide(co.Matcher([ranged]), "Example Grocer", amount="-50.01") is None
        assert _decide(co.Matcher([ranged]), "Example Grocer", amount="-10.00") is None
        # _decide's line is dated 2026-01-05: both days are included.
        assert _decide(co.Matcher([dated]), "Example Grocer") == 0
        later = replace(dated, effective_from=date(2026, 1, 6), effective_to=None)
        assert _decide(co.Matcher([later]), "Example Grocer") is None

    def test_misses_name_the_condition_that_left_a_line_out(self) -> None:
        matcher = co.Matcher(
            [
                _override(0, "contains", "grocer", amount_exact=D("-99.00")),
                _override(1, "contains", "grocer", effective_from=date(2027, 1, 1)),
                _override(2, "contains", "grocer", file_account="Card", amount_exact=D("-1.00")),
                _override(3, "contains", "grocer"),  # no amount or dates: never a miss
            ]
        )
        found = matcher.misses(
            file_account="Checking",
            payee="Example Grocer",
            amount=D("-10.00"),
            date=date(2026, 1, 5),
            file_category="Shopping",
        )
        # Entry 2 is left out by its file account, not by its amount.
        assert [(o.index, a, d) for o, a, d in found] == [(0, True, False), (1, False, True)]

    def test_amount_keeps_the_small_deposits_of_the_same_payee(
        self, seeded_more: None, client: TestClient
    ) -> None:
        for over in ({"amount_exact": "2500.00"}, {"amount_min": "1000.00"}):
            preview = _post(client, _qif_dated(PAYROLL), [_employer(**over)], preview=True)
            entry = _report(preview)[0]
            assert (entry["rows"], entry["amount"], entry["left_out_by_amount"]) == (
                3,
                "7500.00",
                2,
            ), over
            assert entry["left_out_by_dates"] == 0
            assert "paired_lines" not in entry or entry["paired_lines"] is None
        result = _post(client, _qif_dated(PAYROLL), [_employer(amount_exact="2500.00")])
        assert _report(result)[0]["left_out_by_amount"] == 2
        got = _categories(client)
        assert got[(EMPLOYER, "2500.00")] == "income.wages"
        assert got[(EMPLOYER, "45.00")] == "income.salary"
        assert got[(EMPLOYER, "60.00")] == "income.salary"

    def test_dates_send_only_the_later_split_lines_to_an_account(
        self, seeded_more: None, client: TestClient
    ) -> None:
        """The issue's example: one entry sends the no-category lines from
        October 2024 on to the retirement account; the earlier plugs stay."""
        contributions = _employer(
            file_categories=[None],
            effective_from="2024-10-01",
            category="[Retirement]",
        )
        content = _qif_dated(PAYCHECKS, accounts=("Retirement",))
        preview = _post(client, content, [contributions], preview=True)
        entry = _report(preview)[0]
        assert (entry["rows"], entry["lines"], entry["amount"]) == (2, 2, "-1200.00")
        assert entry["left_out_by_dates"] == 2
        result = _post(client, content, [contributions])
        assert result["category_overrides"] == preview["category_overrides"]
        assert result["transfers_created"] == 2
        accounts = client.get("/accounts", params={"include_balances": True}).json()
        balances = {a["path"]: D(a["balance"]) for a in accounts}
        assert balances["assets.retirement"] == D("1200.00")
        assert balances["assets.checking"] == D("6790.00")

    def test_qif_and_csv_agree(self, seeded_more: None, client: TestClient) -> None:
        overrides = [
            _employer(amount_exact="2500.00", effective_to="2026-02-28"),
            _employer(amount_max="100.00", category="income.reimbursements"),
        ]
        qif = _post(client, _qif_dated(PAYROLL), overrides, preview=True)
        csv = _post(client, _csv_dated(PAYROLL), overrides, fmt="csv", preview=True)
        for key in ("category_overrides", "category_overrides_unmatched", "category_summary"):
            assert csv[key] == qif[key]
        report = _report(qif)
        assert (report[0]["rows"], report[0]["left_out_by_amount"]) == (2, 2)
        assert report[0]["left_out_by_dates"] == 1
        assert (report[1]["rows"], report[1]["left_out_by_amount"]) == (2, 3)

    def test_an_entry_its_amount_leaves_out_entirely_says_so(
        self, seeded_more: None, client: TestClient
    ) -> None:
        preview = _post(
            client,
            _qif_dated(PAYROLL),
            [_employer(amount_exact="-2500.00"), _employer(effective_from="2030-01-01")],
            preview=True,
        )
        assert preview["category_overrides_unmatched"] == [0, 1]
        by_amount, by_dates = preview["category_overrides_unmatched_detail"]
        assert (by_amount["left_out_by_amount"], by_amount["left_out_by_dates"]) == (5, 0)
        assert "its amount leaves out 5" in by_amount["hint"]
        assert "negative" in by_amount["hint"]
        assert (by_dates["left_out_by_amount"], by_dates["left_out_by_dates"]) == (0, 5)
        assert "its dates leave out 5" in by_dates["hint"]

    def test_the_audit_trail_keeps_the_conditions(
        self, seeded_more: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _post(client, _qif_dated(PAYROLL), [_employer(amount_exact="2500.00")])
        (batch,) = _audits(migrated_engine, "qif.import")
        (entry,) = batch["category_overrides"]
        assert (entry["amount_exact"], entry["left_out_by_amount"]) == ("2500.00", 2)
        rows = _audits(migrated_engine, "transaction.import_override")
        assert {row["override"]["amount_exact"] for row in rows} == {"2500.00"}

    @pytest.mark.parametrize(
        ("over", "message"),
        [
            ({"amount_exact": "1.00", "amount_min": "0.00"}, "not both"),
            ({"amount_min": "10.00", "amount_max": "-10.00"}, "is above amount_max"),
            ({"effective_from": "2026-02-01", "effective_to": "2026-01-01"}, "is after"),
            ({"within_days": 2}, "only to an [account] target"),
        ],
    )
    def test_a_range_that_holds_nothing_is_refused(
        self, seeded_more: None, client: TestClient, over: dict[str, Any], message: str
    ) -> None:
        for route in ("/import/qif/preview", "/import/qif"):
            resp = client.post(
                route,
                json={
                    "content": _qif_dated(PAYROLL),
                    "account_map": DATED_MAP,
                    "category_overrides": [_employer(**over)],
                },
            )
            assert resp.status_code == 422, resp.text
            assert message in resp.json()["detail"], resp.text

    def test_within_days_past_the_widest_transfer_window_is_refused(
        self, seeded_more: None, client: TestClient
    ) -> None:
        resp = client.post(
            "/import/qif/preview",
            json={
                "content": _qif_dated(PAYROLL),
                "account_map": DATED_MAP,
                "category_overrides": [
                    _employer(category="[Harbor]", within_days=co.MAX_WITHIN_DAYS + 1)
                ],
            },
        )
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# #893: [File account] pairs the other register's side a few days away
# ---------------------------------------------------------------------------


def _autopay(account: str, other: str, **over: Any) -> dict[str, Any]:
    return {
        "payee": {"mode": "contains", "text": "card autopay"},
        "file_account": account,
        "category": f"[{other}]",
        **over,
    }


BOTH_WAYS = [_autopay("Checking", "Card"), _autopay("Card", "Checking")]


def _autopay_rows(*pairs: tuple[date | None, date | None]) -> list[Dated]:
    """Each pair: the checking side's date and the card side's (None: that
    register has no row), both unlinked and under categories."""
    rows: list[Dated] = []
    for checking, card in pairs:
        if checking is not None:
            rows.append((checking, "-500.00", "CARD AUTOPAY", "Bills", "Checking", None))
        if card is not None:
            rows.append(
                (card, "500.00", "CARD AUTOPAY", "Transfer:Credit Card Payment", "Card", None)
            )
    return sorted(rows, key=lambda r: (r[4], r[0]))


def _balances(client: TestClient) -> dict[str, Decimal]:
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    return {a["path"]: D(a["balance"]) for a in accounts if not a["path"].startswith("assets.r")}


class TestPairingAcrossDays:
    def test_two_sides_dated_apart_are_one_transfer(
        self, seeded_more: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The issue's example: checking pays on the 3rd, the card shows it
        on the 1st. Both sides sent to each other are one transfer, booked
        on the earlier date; a second run writes nothing."""
        content = _qif_dated(_autopay_rows((date(2026, 1, 3), date(2026, 1, 1))))
        preview = _post(client, content, BOTH_WAYS, preview=True)
        for entry in preview["category_overrides"]:
            assert (entry["paired_lines"], entry["most_days_apart"]) == (1, 2)
            assert (entry["unpaired_lines"], entry["unpaired_dates"]) == (0, [])
            assert entry["within_days"] == co.DEFAULT_WITHIN_DAYS
        result = _post(client, content, BOTH_WAYS)
        assert result["transfers_created"] == 1
        assert result["category_overrides"] == preview["category_overrides"]
        balances = _balances(client)
        assert (balances["assets.checking"], balances["liabilities.card"]) == (
            D("-500.00"),
            D("500.00"),
        )
        page = client.get("/transactions", params={"account": "assets.checking"}).json()
        (transfer,) = page["items"]
        assert transfer["is_transfer"] and transfer["date"] == "2026-01-01"
        state = _row_state(migrated_engine)
        again = _post(client, content, BOTH_WAYS)
        assert (again["imported"], again["transfers_created"]) == (0, 0)
        assert _row_state(migrated_engine) == state

    def test_outside_the_window_each_side_books_alone_and_the_preview_says_where(
        self, seeded_more: None, client: TestClient
    ) -> None:
        content = _qif_dated(_autopay_rows((date(2026, 1, 13), date(2026, 1, 1))))
        for overrides, days in (
            (BOTH_WAYS, co.DEFAULT_WITHIN_DAYS),
            ([_autopay("Checking", "Card", within_days=0), BOTH_WAYS[1]], 0),
        ):
            preview = _post(client, content, overrides, preview=True)
            checking, card = preview["category_overrides"]
            assert (checking["within_days"], checking["paired_lines"]) == (days, 0)
            assert (checking["unpaired_lines"], checking["unpaired_dates"]) == (1, ["2026-01-13"])
            assert (card["unpaired_lines"], card["unpaired_dates"]) == (1, ["2026-01-01"])
        # Twelve days apart pair once the window says so.
        wide = [_autopay("Checking", "Card", within_days=12), _autopay("Card", "Checking")]
        preview = _post(client, content, wide, preview=True)
        assert [e["paired_lines"] for e in preview["category_overrides"]] == [0, 0]
        wide[1]["within_days"] = 12
        preview = _post(client, content, wide, preview=True)
        assert [e["paired_lines"] for e in preview["category_overrides"]] == [1, 1]
        assert _post(client, content, wide)["transfers_created"] == 1

    def test_the_nearest_date_pairs_and_no_line_pairs_twice(
        self, seeded_more: None, client: TestClient
    ) -> None:
        """Two checking payments around one card row: the nearer one pairs,
        the other books alone; the card row is used once."""
        content = _qif_dated(
            _autopay_rows(
                (date(2026, 1, 3), None),
                (date(2026, 1, 6), date(2026, 1, 5)),
            )
        )
        preview = _post(client, content, BOTH_WAYS, preview=True)
        checking, card = preview["category_overrides"]
        assert (checking["paired_lines"], checking["most_days_apart"]) == (1, 1)
        assert (checking["unpaired_lines"], checking["unpaired_dates"]) == (1, ["2026-01-03"])
        assert (card["paired_lines"], card["unpaired_lines"]) == (1, 0)
        assert _post(client, content, BOTH_WAYS)["transfers_created"] == 2

    def test_equal_distances_pair_in_file_order(
        self, seeded_more: None, client: TestClient
    ) -> None:
        """One card row exactly between two checking payments: the first in
        the file pairs."""
        content = _qif_dated(
            _autopay_rows(
                (date(2026, 1, 3), None),
                (date(2026, 1, 7), date(2026, 1, 5)),
            )
        )
        checking, _ = _post(client, content, BOTH_WAYS, preview=True)["category_overrides"]
        assert checking["unpaired_dates"] == ["2026-01-07"]

    def test_one_side_sent_pairs_with_the_others_link_back(
        self, seeded_more: None, client: TestClient
    ) -> None:
        """The card register links its side to checking ([Checking]) two days
        earlier, with no mirror in checking's register; the checking row is
        sent to the card. They pair: one transfer, not two."""
        content = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            "D1/3'26\nT-500.00\nPCARD AUTOPAY\nLBills\n^\n"
            "!Account\nNCard\nTCCard\n^\n!Type:CCard\n"
            "D1/1'26\nT500.00\nPCARD AUTOPAY\nL[Checking]\n^\n"
        )
        preview = _post(client, content, [BOTH_WAYS[0]], preview=True)
        (entry,) = preview["category_overrides"]
        assert (entry["paired_lines"], entry["unpaired_lines"]) == (1, 0)
        assert _post(client, content, [BOTH_WAYS[0]])["transfers_created"] == 1

    def test_qif_and_csv_pair_alike(self, seeded_more: None, client: TestClient) -> None:
        rows = _autopay_rows((date(2026, 1, 3), date(2026, 1, 1)), (date(2026, 2, 13), None))
        qif = _post(client, _qif_dated(rows), BOTH_WAYS, preview=True)
        csv = _post(client, _csv_dated(rows), BOTH_WAYS, fmt="csv", preview=True)
        assert csv["category_overrides"] == qif["category_overrides"]
        assert [e["paired_lines"] for e in qif["category_overrides"]] == [1, 1]
        assert qif["category_overrides"][0]["unpaired_dates"] == ["2026-02-13"]

    def test_pairing_moves_no_identity_but_the_later_sides_transfer(
        self, migrated_engine: Engine
    ) -> None:
        """Pure: every row's content hash and every leg's one-leg identity is
        the one the same file has with same-day pairing only (within_days 0,
        the earlier behaviour), and the pair takes the identity the earlier
        side had alone, so a run made before the window existed finds it."""
        from purser import qif_import
        from purser.core import qif as core_qif

        rows = _autopay_rows((date(2026, 1, 3), date(2026, 1, 1)), (date(2026, 2, 13), None))
        content = _qif_dated([*rows, *PAYROLL])
        parsed = core_qif.parse(content)

        def collect(days: int | None) -> Any:
            overrides = [
                _override(
                    i,
                    "contains",
                    "card autopay",
                    file_account=account,
                    category=f"[{other}]",
                    within_days=days,
                )
                for i, (account, other) in enumerate((("Checking", "Card"), ("Card", "Checking")))
            ]
            return qif_import._collect(parsed, {}, matcher=co.Matcher(overrides))

        alone, paired = collect(0), collect(None)
        assert [i.content_hash for i in paired.row_items] == [
            i.content_hash for i in alone.row_items
        ]
        legs = lambda c: sorted(  # noqa: E731
            (leg.qif_name, leg.date, leg.flat_hash) for g in c.groups for leg in g.legs
        )
        assert legs(paired) == legs(alone)
        assert len(alone.groups) == 3 and len(paired.groups) == 2
        joined = next(g for g in paired.groups if len(g.legs) == 2)
        earlier = next(
            g for g in alone.groups if g.legs[0].qif_name == "Card"
        )  # the card side, on the 1st
        assert joined.transfer_hash == earlier.transfer_hash
        assert paired.all_hashes - alone.all_hashes == set()
