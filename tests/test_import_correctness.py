"""Import correctness (wave 1): categories rooted once per file category
(#821), the preview's categories (#820, API half), one transfer booked once
(#837).

Everything is synthetic: example payees, example accounts, round amounts.
"""

import dataclasses
import hashlib
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser import crypto, qif_import
from tests.conftest import reset_db
from tests.test_import_pairing import _test_keys

D = Decimal

ACCOUNT_MAP = {
    "Checking": "assets.checking",
    "Card": "liabilities.card",
    "Savings": "assets.savings",
}


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Example Card", "credit_card", "liabilities.card"),
        ("Savings", "savings", "assets.savings"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _post(
    client: TestClient,
    content: str,
    *,
    fmt: str = "qif",
    preview: bool = False,
    status: int = 200,
    **extra: Any,
) -> dict[str, Any]:
    route = f"/import/{fmt}/preview" if preview else f"/import/{fmt}"
    resp = client.post(route, json={"content": content, "account_map": ACCOUNT_MAP, **extra})
    assert resp.status_code == status, resp.text
    result: dict[str, Any] = resp.json()
    return result


def _qif(*accounts: tuple[str, list[str]]) -> str:
    """(file account, its records) -> a QIF export; each record is the
    lines between ``^`` separators."""
    out = []
    for name, records in accounts:
        kind = "CCard" if name == "Card" else "Bank"
        out.append(f"!Account\nN{name}\nT{kind}\n^\n!Type:{kind}\n")
        out.extend(f"{record}\n^\n" for record in records)
    return "".join(out)


def _row(day: str, amount: str, payee: str, label: str = "") -> str:
    return f"D{day}\nT{amount}\nP{payee}" + (f"\nL{label}" if label else "")


def _categories(engine: Engine) -> dict[str, Decimal]:
    """Category path -> the total booked there (spending positive), over
    live rows."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path::text, SUM(p.amount) FROM postings p"
                " JOIN accounts a ON a.id = p.account_id"
                " JOIN transactions t ON t.id = p.transaction_id"
                " WHERE a.is_virtual AND t.status <> 'void' GROUP BY a.path"
            )
        ).all()
    return {path: D(total) for path, total in rows}


def _balances(engine: Engine) -> dict[str, Decimal]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path::text, SUM(p.amount) FROM postings p"
                " JOIN accounts a ON a.id = p.account_id"
                " JOIN transactions t ON t.id = p.transaction_id"
                " WHERE NOT a.is_virtual AND t.status <> 'void' GROUP BY a.path"
            )
        ).all()
    return {path: D(total) for path, total in rows}


def _rows(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one())


# ---------------------------------------------------------------------------
# #821: one root per file category
# ---------------------------------------------------------------------------

PURCHASE_AND_REFUND = _qif(
    (
        "Checking",
        [
            _row("1/5'26", "-80.00", "Example Store", "Shopping"),
            _row("1/9'26", "12.00", "Example Store", "Shopping"),
            _row("1/10'26", "300.00", "Example Employer", "Bonus"),
            _row("1/11'26", "-20.00", "Example Employer", "Bonus"),
        ],
    )
)


class TestCategoryRoot:
    def test_a_refund_lands_in_its_purchases_category(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        result = _post(client, PURCHASE_AND_REFUND)
        created = set(result["categories_created"])
        assert {"expenses.shopping", "income.bonus"} <= created
        assert not {"income.shopping", "expenses.bonus"} & created
        booked = _categories(migrated_engine)
        # Spending net of the refund; income net of the claw-back.
        assert booked["expenses.shopping"] == D("80.00") - D("12.00")
        assert booked["income.bonus"] == D("20.00") - D("300.00")  # income is negative
        assert "income.shopping" not in booked and "expenses.bonus" not in booked

    def test_csv_roots_the_same_way(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        content = (
            "Date,Payee,Amount,Category\n"
            "2026-01-05,Example Store,-80.00,Shopping\n"
            "2026-01-09,Example Store,12.00,Shopping\n"
        )
        resp = client.post(
            "/import/csv",
            json={"content": content, "account_map": {"__default__": "assets.checking"}},
        )
        assert resp.status_code == 200, resp.text
        assert "income.shopping" not in resp.json()["categories_created"]
        assert _categories(migrated_engine)["expenses.shopping"] == D("68.00")

    def test_the_files_own_category_type_wins_over_the_sign(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A QIF category list marks Shopping an expense: a month of refunds
        alone still lands in it, never in income."""
        content = "!Type:Cat\nNShopping\nE\n^\nNSide Work\nI\n^\n" + _qif(
            (
                "Checking",
                [
                    _row("1/9'26", "12.00", "Example Store", "Shopping"),
                    _row("1/12'26", "-5.00", "Example Client", "Side Work"),
                ],
            )
        )
        result = _post(client, content)
        created = set(result["categories_created"])
        assert {"expenses.shopping", "income.side_work"} <= created
        assert not {"income.shopping", "expenses.side_work"} & created

    def test_a_mapped_category_keeps_its_target_whatever_the_sign(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        result = _post(client, PURCHASE_AND_REFUND, category_map={"Shopping": "expenses.household"})
        assert "expenses.household" in result["categories_created"]
        assert _categories(migrated_engine)["expenses.household"] == D("68.00")

    def test_one_root_per_category_is_pure(self) -> None:
        roots = qif_import.category_roots(
            [("A", D("-5")), ("A", D("3")), ("B", D("5")), ("B", D("-1")), ("C", D("0"))],
            kinds={"B": "expense"},
        )
        assert roots == {"A": "expenses", "B": "expenses", "C": "expenses"}


# ---------------------------------------------------------------------------
# #837: one transfer booked once
# ---------------------------------------------------------------------------


class TestOneTransferOnce:
    def test_two_dates_for_one_transfer_book_one_transfer(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#837 item 1: the paying register dates it the 1st, the receiving
        one the 3rd; both link the other by name."""
        content = _qif(
            ("Checking", [_row("1/1'26", "-500.00", "Move", "[Savings]")]),
            ("Savings", [_row("1/3'26", "500.00", "Move", "[Checking]")]),
        )
        result = _post(client, content)
        assert result["transfers_created"] == 1
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("-500.00"),
            D("500.00"),
        )
        rows = _rows(migrated_engine)
        assert _post(client, content)["transfers_created"] == 0
        assert _rows(migrated_engine) == rows

    def test_csv_pairs_two_dates_for_one_transfer(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#837 item 1 for CSV, whose rows link the other account the same way."""
        content = (
            "Date,Payee,Amount,Category,Account\n"
            "2026-01-01,Move,-500.00,[Savings],Checking\n"
            "2026-01-03,Move,500.00,[Checking],Savings\n"
        )
        result = _post(client, content, fmt="csv")
        assert result["transfers_created"] == 1
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("-500.00"),
            D("500.00"),
        )
        rows = _rows(migrated_engine)
        assert _post(client, content, fmt="csv")["transfers_created"] == 0
        assert _rows(migrated_engine) == rows

    def test_csv_amount_text_and_changed_cutoffs(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#837 items 2 and 3 for CSV: ``500`` and ``500.00`` are one
        transfer, and a run with the savings side inside its cutoff adds no
        one-leg copy."""
        content = (
            "Date,Payee,Amount,Category,Account\n"
            "2026-01-10,Move,-500,[Savings],Checking\n"
            "2026-01-10,Move,500.00,[Checking],Savings\n"
        )
        assert _post(client, content, fmt="csv")["transfers_created"] == 1
        rows = _rows(migrated_engine)
        again = _post(
            client, content, fmt="csv", account_options={"Savings": {"cutoff": "2026-01-05"}}
        )
        assert (again["imported"], again["transfers_created"]) == (0, 0)
        assert _rows(migrated_engine) == rows
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("-500.00"),
            D("500.00"),
        )

    def test_amount_text_does_not_split_one_transfer(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#837 item 2: ``500`` on one side and ``500.00`` on the other."""
        content = _qif(
            ("Checking", [_row("1/1'26", "-500", "Move", "[Savings]")]),
            ("Savings", [_row("1/1'26", "500.00", "Move", "[Checking]")]),
        )
        result = _post(client, content)
        assert result["transfers_created"] == 1
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("-500.00"),
            D("500.00"),
        )

    def test_changed_cutoffs_never_add_a_one_leg_copy(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#837 item 3: imported whole, then again with the savings side
        inside its cutoff."""
        content = _qif(
            ("Checking", [_row("1/10'26", "-500.00", "Move", "[Savings]")]),
            ("Savings", [_row("1/10'26", "500.00", "Move", "[Checking]")]),
        )
        assert _post(client, content)["transfers_created"] == 1
        rows = _rows(migrated_engine)
        again = _post(client, content, account_options={"Savings": {"cutoff": "2026-01-05"}})
        assert (again["imported"], again["transfers_created"]) == (0, 0)
        assert _rows(migrated_engine) == rows
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("-500.00"),
            D("500.00"),
        )


# ---------------------------------------------------------------------------
# #837: how an amount is written never matters
# ---------------------------------------------------------------------------


def _move(day: int, amount: str, payee: str, other: str) -> str:
    return _row(f"1/{day}'26", amount, payee, f"[{other}]")


def _entry(account: str, other: str) -> dict[str, Any]:
    return {
        "payee": {"mode": "contains", "text": "online transfer"},
        "file_account": account,
        "category": f"[{other}]",
    }


class TestTheTypedAmount:
    def test_an_amount_to_the_cent_keeps_the_identity_it_always_had(self) -> None:
        """The written form is fixed: an amount to the cent hashes exactly as
        the key text before #837 did, so no transfer already in a ledger is
        booked again. Changing the form re-books everyone's history."""

        def old(key: str) -> str:
            return crypto.keyed_hash(hashlib.sha256(key.encode()).hexdigest())

        with _test_keys():
            cents = old("qif-transfer|Checking|Savings|2026-01-01|500.00")
            for written in ("-500.00", "500", "500.0", "-500.000"):
                assert (
                    qif_import._transfer_hash("Savings", "Checking", "2026-01-01", D(written))
                    == cents
                )
            assert qif_import._transfer_hash(
                "Checking", "Savings", "2026-01-01", D("500.00"), 2
            ) == old("qif-transfer|Checking|Savings|2026-01-01|500.00|#2")
            # More than cents: every digit, never rounded.
            assert qif_import._transfer_hash(
                "Checking", "Savings", "2026-01-01", D("0.1250")
            ) == old("qif-transfer|Checking|Savings|2026-01-01|0.125")

    def test_a_register_that_writes_one_amount_two_ways_imports_again_without_a_cutoff(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Before #837, ``500`` and ``500.0`` on one day were two identities
        whose one-leg rows shared one key, and a run without the first run's
        cutoff refused ("changed during the import"). In one written form
        they are two repeats of one identity, each with its own row."""
        content = _qif(
            (
                "Checking",
                [_move(1, "500", "Move", "Savings"), _move(1, "500.0", "Move", "Savings")],
            ),
            (
                "Savings",
                [_move(1, "-500", "Move", "Checking"), _move(1, "-500", "Move", "Checking")],
            ),
        )
        _post(client, content, account_options={"Savings": {"cutoff": "2026-01-01"}})
        _post(client, content)
        balances = _balances(migrated_engine)
        assert (balances["assets.checking"], balances["assets.savings"]) == (
            D("1000.00"),
            D("-1000.00"),
        )
        rows = _rows(migrated_engine)
        assert _post(client, content)["transfers_created"] == 0
        assert _rows(migrated_engine) == rows


# Files of the properties: Checking links Savings and Card. A row is
# (account, day, amount, payee, label); its amount is spelled when written.
_PROPERTY_ACCOUNTS = [
    ("Checking", "checking", "assets.checking"),
    ("Savings", "savings", "assets.savings"),
    ("Card", "credit_card", "liabilities.card"),
]
_PROPERTY_MAP = {
    "Checking": "assets.checking",
    "Savings": "assets.savings",
    "Card": "liabilities.card",
}
_Row = tuple[str, int, Decimal, str, str]


def _spellings(value: Decimal) -> list[str]:
    """Ways a file writes one amount: ``500``, ``500.0``, ``500.00``."""
    sign = "-" if value < 0 else ""
    cents = abs(value).quantize(D("0.01"))
    forms = {str(cents), format(cents.normalize(), "f")}
    if cents == cents.to_integral():
        forms |= {str(cents.to_integral()), f"{cents.to_integral()}.0"}
    return sorted(sign + form for form in forms)


@st.composite
def _files(draw: st.DrawFn) -> tuple[list[_Row], list[dict[str, Any]]]:
    """Small files: transfers between Checking and Savings or Card that both
    registers link (sides on one day or a few days apart, either side
    sometimes missing), and "Online transfer" rows near the other register's
    side that an entry sends to the other account."""
    rows: list[_Row] = []
    entries: list[dict[str, Any]] = []
    for _ in range(draw(st.integers(min_value=1, max_value=4))):
        other = draw(st.sampled_from(["Savings", "Savings", "Card"]))
        day = draw(st.integers(min_value=1, max_value=4))
        lag = draw(st.sampled_from([0, 0, 1, 2, 3, 5]))
        value = draw(st.sampled_from([D("500"), D("75.5")]))
        out = draw(st.booleans())
        keep = draw(st.sampled_from(["both", "both", "both", "mine", "theirs"]))
        mine_day, their_day = (day, day + lag) if draw(st.booleans()) else (day + lag, day)
        mine, theirs = (-value, value) if out else (value, -value)
        if keep != "theirs":
            rows.append(("Checking", mine_day, mine, "Move", f"[{other}]"))
        if keep != "mine":
            rows.append((other, their_day, theirs, "Move", "[Checking]"))
        if other == "Savings" and draw(st.booleans()):
            account, near, amount = (
                ("Checking", their_day, mine)
                if draw(st.booleans())
                else ("Savings", mine_day, theirs)
            )
            rows.append(
                (account, near + draw(st.integers(1, 2)), amount, "Online transfer", "Transfers")
            )
            if not any(e["file_account"] == account for e in entries):
                entries.append(_entry(account, "Savings" if account == "Checking" else "Checking"))
    return rows, entries


def _render(rows: list[_Row], spell: list[int]) -> str:
    """The file, each row's amount written the ``spell[i]``-th way."""
    by_account: dict[str, list[str]] = {"Checking": [], "Savings": [], "Card": []}
    for (account, day, value, payee, label), choice in zip(rows, spell, strict=True):
        forms = _spellings(value)
        by_account[account].append(_row(f"1/{day}'26", forms[choice % len(forms)], payee, label))
    return _qif(*((name, records) for name, records in by_account.items() if records))


def _overrides(entries: list[dict[str, Any]]) -> list[Any]:
    from purser.core import import_overrides as co
    from purser.core.rules import MatchMode

    return [
        co.Override(
            index=i,
            mode=MatchMode.CONTAINS,
            text=e["payee"]["text"],
            category=e["category"],
            file_account=e["file_account"],
        )
        for i, e in enumerate(entries)
    ]


def _plan(content: str, entries: list[dict[str, Any]], cutoffs: dict[str, date]) -> Any:
    """What the planner would do with the file on an empty ledger: the
    actions and the counts, pure."""
    from purser.core import import_overrides as co
    from purser.core import qif as core_qif

    options = {n: qif_import.QifAccountOptions(cutoff=d) for n, d in cutoffs.items()}
    matcher = co.Matcher(_overrides(entries)) if entries else None
    collected = qif_import._collect(core_qif.parse(content), options, matcher=matcher)
    counts, actions = qif_import._classify(collected, set(), set(), None, {})
    return (
        [(type(a).__name__, dataclasses.asdict(a)) for a in actions],
        {name: c.as_dict() for name, c in counts.items()},
    )


_cutoffs = st.dictionaries(
    st.sampled_from(["Checking", "Savings", "Card"]),
    st.integers(min_value=1, max_value=7).map(lambda day: date(2026, 1, day)),
    max_size=2,
)
_spelled = st.lists(st.integers(min_value=0, max_value=3), min_size=16, max_size=16)


class TestSpellingProperty:
    @settings(max_examples=400, deadline=None)
    @given(file=_files(), cutoffs=_cutoffs, one=_spelled, other=_spelled)
    def test_a_file_plans_the_same_however_its_amounts_are_written(
        self,
        file: tuple[list[_Row], list[dict[str, Any]]],
        cutoffs: dict[str, date],
        one: list[int],
        other: list[int],
    ) -> None:
        """The same file with each amount written another way (``500``,
        ``500.0``, ``500.00``) plans the same rows, identities and counts,
        with entries, cutoffs and sides dated apart."""
        rows, entries = file
        with _test_keys():
            first = _plan(_render(rows, one[: len(rows)]), entries, cutoffs)
            second = _plan(_render(rows, other[: len(rows)]), entries, cutoffs)
        assert first == second


class TestImportTwiceProperty:
    @settings(max_examples=60, deadline=None)
    @given(file=_files(), cutoffs=_cutoffs, spell=_spelled)
    def test_the_same_request_twice_adds_nothing(
        self,
        migrated_engine: Engine,
        file: tuple[list[_Row], list[dict[str, Any]]],
        cutoffs: dict[str, date],
        spell: list[int],
    ) -> None:
        """Import a file, then the same request again: no row is added and
        no balance moves (CLAUDE.md guardrail 3)."""
        from purser import ledger as ls
        from purser.db import get_sessionmaker

        rows, entries = file
        content = _render(rows, spell[: len(rows)])
        reset_db(migrated_engine)
        with get_sessionmaker()() as s:
            for name, type_, path in _PROPERTY_ACCOUNTS:
                ls.create_account(s, name=name, type_=type_, path=path, actor_token_id=None)
            s.commit()

            def run() -> None:
                qif_import.import_qif(
                    s,
                    content=content,
                    account_map=_PROPERTY_MAP,
                    account_options={
                        n: qif_import.QifAccountOptions(cutoff=d) for n, d in cutoffs.items()
                    },
                    category_overrides=_overrides(entries) or None,
                    token=None,
                )
                s.commit()

            run()
            count, balances = _rows(migrated_engine), _balances(migrated_engine)
            run()
            assert _rows(migrated_engine) == count
            assert _balances(migrated_engine) == balances


# ---------------------------------------------------------------------------
# #820 (API half): the preview's categories are the commit's
# ---------------------------------------------------------------------------


class TestPreviewCategories:
    def test_the_preview_lists_what_the_commit_creates(
        self, seeded: None, client: TestClient
    ) -> None:
        content = PURCHASE_AND_REFUND + _qif(
            (
                "Card",
                [
                    "D1/6'26\nT-30.00\nPExample Store\nL--Split--\n"
                    "SHome:Garden\n$-20.00\nSShopping\n$-10.00",
                ],
            )
        )
        overrides = [
            {
                "payee": {"mode": "equals", "text": "Example Employer"},
                "category": "income.wages.bonus",
            }
        ]
        preview = _post(client, content, preview=True, category_overrides=overrides)
        assert preview["category_paths"] == {
            "Home:Garden": "expenses.home.garden",
            "Shopping": "expenses.shopping",
        }
        assert preview["categories_unresolved"] == []
        result = _post(client, content, category_overrides=overrides)
        assert preview["categories_created"] == sorted(result["categories_created"])
        assert "income.wages.bonus" in result["categories_created"]
        # Nothing left to create on a second look.
        assert _post(client, content, preview=True)["categories_created"] == []

    def test_a_category_with_no_path_is_named_where_the_commit_refuses(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        content = _qif(
            (
                "Checking",
                [
                    _row("1/5'26", "-8.00", "Example Kiosk", "???"),
                    _row("1/6'26", "-9.00", "Example Store", "Shopping"),
                ],
            )
        )
        preview = _post(client, content, preview=True)
        (unresolved,) = preview["categories_unresolved"]
        assert unresolved["name"] == "???"
        refused = client.post("/import/qif", json={"content": content, "account_map": ACCOUNT_MAP})
        assert refused.status_code == 422
        assert refused.json()["detail"] == unresolved["error"]
        assert _rows(migrated_engine) == 0
        # Mapped, or with its rows behind the cutoff, it no longer refuses.
        mapped = _post(client, content, preview=True, category_map={"???": "expenses.misc"})
        assert mapped["categories_unresolved"] == []
        cut = _post(
            client,
            content,
            preview=True,
            account_options={"Checking": {"cutoff": "2026-01-05"}},
        )
        assert cut["categories_unresolved"] == []
        assert _post(client, content, account_options={"Checking": {"cutoff": "2026-01-05"}})


# ---------------------------------------------------------------------------
# #1008: a categorized row the pairing made a transfer is reported
# ---------------------------------------------------------------------------


class TestPairedReport:
    def test_the_result_names_each_categorized_row_pairing_replaced(
        self, seeded: None, client: TestClient
    ) -> None:
        """A paycheck split in checking sends part to savings; savings holds
        the bank's deposit a day later, which a rule had called income. They
        pair, and the result says which row and what it was."""
        from tests.test_qif import _seed_feed_flat

        _seed_feed_flat(
            account_path="assets.savings",
            when=date(2026, 6, 18),
            tag="1008-categorized",
            amount="1500.00",
            description="EXAMPLE DEPOSIT",
        )
        _seed_feed_flat(
            account_path="assets.savings",
            when=date(2026, 6, 20),
            tag="1008-categorized-2",
            amount="-40.00",
            description="EXAMPLE FEE",
        )
        content = _qif(
            (
                "Checking",
                [
                    "D6/17'26\nT2500.00\nPExample Employer\nL--Split--\n"
                    "SSalary\n$4000.00\nS[Savings]\n$-1500.00",
                ],
            )
        )
        result = _post(client, content, account_options={"Savings": {"cutoff": "2026-06-01"}})
        assert result["transfers_auto_linked"] == 1
        paired = result["transfers_paired"]
        assert paired["count"] == 1 and paired["rows_withheld"] is False
        (row,) = paired["rows"]
        assert (row["file_account"], row["date"], row["names_account"]) == (
            "Checking",
            "2026-06-18",
            "assets.savings",
        )
        assert D(row["amount"]) == D("1500.00")
        assert row["categories"] == ["income.feed_seed"]
        assert result["transfers_unpaired"]["count"] == 0


# ---------------------------------------------------------------------------
# The invariant: re-importing a file books nothing, whatever changed
# ---------------------------------------------------------------------------

# (day of the paying side, days the receiving side is dated later, amount
# text on the paying side, amount text on the receiving side)
_transfers = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=20),
        st.integers(min_value=0, max_value=5),
        st.sampled_from(["500", "500.0", "500.00", "75.5", "75.50"]),
        st.sampled_from(["500", "500.0", "500.00", "75.5", "75.50"]),
    ),
    min_size=1,
    max_size=6,
)
_cutoff = st.one_of(st.none(), st.integers(min_value=1, max_value=28))


class TestReimportProperty:
    @settings(max_examples=15, deadline=None)
    @given(transfers=_transfers, checking=_cutoff, savings=_cutoff)
    def test_a_second_run_with_other_cutoffs_books_nothing(
        self,
        migrated_engine: Engine,
        transfers: list[tuple[int, int, str, str]],
        checking: int | None,
        savings: int | None,
    ) -> None:
        """Transfers whose sides are dated apart and whose amounts are
        written differently, imported whole and then again under any
        cutoffs: the second run creates nothing and moves no balance."""
        from purser import ledger as ls
        from purser.db import get_sessionmaker

        out_rows, in_rows = [], []
        for day, later, paid, received in transfers:
            if D(paid) != D(received):
                received = paid
            out_rows.append(_row(f"1/{day}'26", f"-{paid}", "Move", "[Savings]"))
            in_rows.append(_row(f"1/{day + later}'26", received, "Move", "[Checking]"))
        content = _qif(("Checking", out_rows), ("Savings", in_rows))
        reset_db(migrated_engine)
        with get_sessionmaker()() as s:
            for name, type_, path in [
                ("Checking", "checking", "assets.checking"),
                ("Savings", "savings", "assets.savings"),
            ]:
                ls.create_account(s, name=name, type_=type_, path=path, actor_token_id=None)
            s.commit()
            account_map = {"Checking": "assets.checking", "Savings": "assets.savings"}
            first = qif_import.import_qif(s, content=content, account_map=account_map, token=None)
            s.commit()
            assert first["transfers_created"] >= 1
            balances, rows = _balances(migrated_engine), _rows(migrated_engine)
            options = {
                name: qif_import.QifAccountOptions(cutoff=date(2026, 1, day))
                for name, day in (("Checking", checking), ("Savings", savings))
                if day is not None
            }
            again = qif_import.import_qif(
                s, content=content, account_map=account_map, account_options=options, token=None
            )
            s.commit()
            assert again["imported"] == again["transfers_created"] == 0
            assert _rows(migrated_engine) == rows
            assert _balances(migrated_engine) == balances
