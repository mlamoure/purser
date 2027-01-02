"""Importing again, after Purser began to read tags, a file it imported before
(issue #1728). ``[Savings]/Trip`` was a category's row then, in each register,
and is a transfer now: no account may take the money twice. Synthetic data
only; money as Decimal strings."""

from contextlib import nullcontext
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from purser import db
from purser.models import Account, Posting, Transaction
from tests.conftest import ADMIN_SETUP, reset_db
from tests.test_import_tags import (
    ACCOUNTS,
    _accounts,
    _list,
    _names,
    _ok,
    _qif,
    _row,
    _send,
    _size,
    before_tags,
)

OUT = _qif(_row("To savings", "-50.00", "[Savings]/Trip"))
INTO = _qif(savings=(_row("To savings", "50.00", "[Checking]/Trip"),))
ONLY_CHECKING = {"account_map": {"Checking": ACCOUNTS["Checking"]}}


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    return _accounts(admin_client)


def _balances(*statuses: str) -> dict[str, Decimal]:
    """What the live postings add up to, per account of the person's own."""
    with db.get_sessionmaker()() as session:
        rows = session.execute(
            select(Account.path, func.sum(Posting.amount))
            .join(Posting, Posting.account_id == Account.id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Transaction.status.in_(statuses or ("posted",)),
                Transaction.superseded_by.is_(None),
                Account.is_virtual.is_(False),
            )
            .group_by(Account.path)
        )
        return {str(path): total for path, total in rows if total}


def _again(client: TestClient, content: str, **extra: Any) -> Any:
    """Import it; the preview says what the import then does."""
    preview = _send(client, content, preview=True, **extra)
    result = _send(client, content, **extra)
    for figure in ("new_transactions", "tags"):
        assert preview[figure] == result[figure]
    return result


def _adds_nothing(client: TestClient, content: str, **extra: Any) -> None:
    before = (_balances(), _size(), _list(client))
    again = _again(client, content, **extra)
    assert (again["new_transactions"], again["completed_transfers"], again["tags"]) == (0, 0, [])
    assert (_balances(), _size(), _list(client)) == before


class TestAFileImportedBeforeTags:
    def test_one_register_with_the_other_account_mapped(self, seeded: TestClient) -> None:
        with before_tags():
            _send(seeded, OUT)
        _adds_nothing(seeded, OUT)
        assert _balances() == {"assets.checking": Decimal("-50")}

    def test_one_register_with_only_its_account_mapped(self, seeded: TestClient) -> None:
        with before_tags():
            _send(seeded, OUT, **ONLY_CHECKING)
        _adds_nothing(seeded, OUT, **ONLY_CHECKING)

    def test_a_longer_export_with_only_its_account_mapped(self, seeded: TestClient) -> None:
        with before_tags():
            _send(seeded, OUT, **ONLY_CHECKING)
        longer = _qif(
            _row("To savings", "-50.00", "[Savings]/Trip"),
            _row("Later", "-60.00", "[Savings]/Trip", "4/5'24"),
        )
        got = _again(seeded, longer, **ONLY_CHECKING)
        assert (got["new_transactions"], got["one_leg_transfers"]) == (1, 1)
        assert _balances() == {"assets.checking": Decimal("-110")}
        assert _names(seeded, "Later") == ["Trip"]

    @pytest.mark.parametrize(
        "plain", ["[Savings]", "[Savings]/Trip\n^\nD3/6'24\nT-1.00\nL[Savings]"]
    )
    def test_a_transfer_without_a_class_still_needs_its_account(
        self, seeded: TestClient, plain: str
    ) -> None:
        body = {"content": _qif(_row("Move", "-50.00", plain)), **ONLY_CHECKING}
        refused = seeded.post("/import/qif", json=body)
        assert refused.status_code == 422
        assert "unmapped file account 'Savings'" in refused.text

    @pytest.mark.parametrize("auto_match", ["when_certain", "recommend"])
    @pytest.mark.parametrize("payees", [("To savings", "To savings"), ("Cafe", "Shop")])
    @pytest.mark.parametrize("moves", [1, 2])
    def test_each_register_in_its_own_file(
        self, seeded: TestClient, auto_match: str, payees: tuple[str, str], moves: int
    ) -> None:
        """Two equal moves on one day, or the household option "Recommend",
        leave the two rows of a move unlinked."""
        _ok(seeded.put("/config", json={"auto_match": auto_match}))
        days = (
            [f"{payees[0]} {n}" for n in range(moves)],
            [f"{payees[1]} {n}" for n in range(moves)],
        )
        out = _qif(*(_row(payee, "-50.00", "[Savings]/Trip") for payee in days[0]))
        into = _qif(savings=tuple(_row(payee, "50.00", "[Checking]/Trip") for payee in days[1]))
        with before_tags():
            _send(seeded, out)
            _send(seeded, into)
        for content in (out, into, out):
            _adds_nothing(seeded, content)
        both = {"assets.checking": Decimal(-50 * moves), "assets.savings": Decimal(50 * moves)}
        assert _balances() == both

    @pytest.mark.parametrize("auto_match", ["when_certain", "recommend"])
    @pytest.mark.parametrize("payees", [("To savings", "To savings"), ("Cafe", "Shop")])
    @pytest.mark.parametrize("moves", [1, 2])
    def test_the_other_register_for_the_first_time(
        self, seeded: TestClient, auto_match: str, payees: tuple[str, str], moves: int
    ) -> None:
        """Each side is booked once, and has its tag."""
        _ok(seeded.put("/config", json={"auto_match": auto_match}))
        out = _qif(*(_row(f"{payees[0]} {n}", "-50.00", "[Savings]/Trip") for n in range(moves)))
        into = _qif(
            savings=tuple(
                _row(f"{payees[1]} {n}", "50.00", "[Checking]/Trip") for n in range(moves)
            )
        )
        with before_tags():
            _send(seeded, out)
        got = _again(seeded, into)
        assert (got["new_transactions"], got["one_leg_transfers"]) == (moves, moves)
        assert got["tags"] == [{"name": "Trip", "transactions": moves, "created": True}]
        both = {"assets.checking": Decimal(-50 * moves), "assets.savings": Decimal(50 * moves)}
        assert _balances() == both
        for content in (out, into):
            _adds_nothing(seeded, content)

    def test_one_more_move_than_the_other_account_has(self, seeded: TestClient) -> None:
        """One row on the other account stands for one move, not for all."""
        with before_tags():
            _send(seeded, OUT)
        into = _qif(savings=tuple(_row(p, "50.00", "[Checking]/Trip") for p in ("One", "Two")))
        got = _again(seeded, into)
        assert got["one_leg_transfers"] == 1
        assert _balances() == {"assets.checking": Decimal("-100"), "assets.savings": Decimal("100")}

    def test_a_row_recategorized_since(self, seeded: TestClient) -> None:
        with before_tags():
            _send(seeded, OUT)
        (row,) = _ok(seeded.get("/transactions", params={"q": "To savings"}))["items"]
        food = {"name": "Food", "type": "category_expense", "path": "expenses.food"}
        assert seeded.post("/accounts", json=food).status_code == 201
        changed = seeded.patch(f"/transactions/{row['id']}", json={"category": "expenses.food"})
        assert changed.status_code == 200, changed.text
        _adds_nothing(seeded, OUT)
        _again(seeded, INTO)
        both = {"assets.checking": Decimal("-50"), "assets.savings": Decimal("50")}
        assert _balances() == both

    def test_a_split_s_transfer_line(self, seeded: TestClient) -> None:
        """The line is inside a split the ledger holds whole."""
        out = _qif("D3/5'24\nT-50.00\nPPay\nS[Savings]/Trip\n$-30.00\nSFees\n$-20.00")
        into = _qif(savings=(_row("Saved", "30.00", "[Checking]/Trip"),))
        with before_tags():
            _send(seeded, out)
        _adds_nothing(seeded, out)
        _again(seeded, into)
        _adds_nothing(seeded, into)
        both = {"assets.checking": Decimal("-50"), "assets.savings": Decimal("30")}
        assert _balances() == both

    def test_a_mark_never_posts_another_row(self, seeded: TestClient) -> None:
        """An uncleared row beside a cleared transfer of one payee, day and
        amount, which share an identity."""
        content = _qif(
            _row("Cafe", "-5.00", "Food"),
            _row("Cafe", "-5.00", "[Savings]/Trip") + "\nC*",
            savings=(_row("Cafe", "5.00", "[Checking]/Trip") + "\nC*",),
        )
        with before_tags():
            _send(seeded, content)
        before = _balances(), _balances("expected")
        again = _again(seeded, content)
        assert (again["new_transactions"], again["promoted"]) == (0, 0)
        assert (_balances(), _balances("expected")) == before

    @pytest.mark.parametrize("label", ["[Savings]/Trip", "[Savings]"])
    @pytest.mark.parametrize("savings", [ACCOUNTS["Savings"], None])
    def test_a_later_mark_posts_it(
        self, seeded: TestClient, label: str, savings: str | None
    ) -> None:
        """Alone in the file, it is posted as any stored row is."""
        other = _row("Cafe", "-1.00", "Food") + "\nC*"
        extra = {"account_map": {**ACCOUNTS, "Savings": savings}}
        with before_tags():
            _send(seeded, _qif(_row("Move", "-50.00", label), other), **extra)
        assert _balances()["assets.checking"] == Decimal("-1")
        got = _again(seeded, _qif(_row("Move", "-50.00", label) + "\nC*", other), **extra)
        assert (got["new_transactions"], got["promoted"]) == (0, 1)
        assert _balances()["assets.checking"] == Decimal("-51")

    def test_a_rule_for_old_uncleared_rows_posts_it(self, seeded: TestClient) -> None:
        content = _qif(
            _row("Move", "-50.00", "[Savings]/Trip"), _row("Cafe", "-1.00", "Food") + "\nC*"
        )
        with before_tags():
            _send(seeded, content)
        rule = {"before": "2024-06-01", "action": "post"}
        assert _again(seeded, content, uncleared_older_than=rule)["promoted"] == 1
        assert _balances() == {"assets.checking": Decimal("-51")}

    @pytest.mark.parametrize("label", ["[Checking]/Fund", "[Checking]"])
    @pytest.mark.parametrize("payees", [("Opening", "Opening"), ("Opening", "Gift")])
    def test_two_opening_balances_of_one_day_and_amount(
        self, seeded: TestClient, label: str, payees: tuple[str, str]
    ) -> None:
        content = _qif(*(_row(payee, "100.00", label) for payee in payees))
        with before_tags():
            _send(seeded, content)
        _adds_nothing(seeded, content)
        assert _balances() == {"assets.checking": Decimal("200")}


class TestTheNewReader:
    @pytest.mark.parametrize("cls", ["", "/Trip"])
    @pytest.mark.parametrize("files", [1, 2])
    @pytest.mark.parametrize("moves", [1, 3])
    @pytest.mark.parametrize("auto_match", ["when_certain", "recommend"])
    def test_a_first_import(
        self, seeded: TestClient, cls: str, files: int, moves: int, auto_match: str
    ) -> None:
        """Every move, a split's line too, is one linked transfer with its tag."""
        _ok(seeded.put("/config", json={"auto_match": auto_match}))
        out = [_row(f"Out {n}", "-50.00", f"[Savings]{cls}") for n in range(moves)]
        into = [_row(f"In {n}", "50.00", f"[Checking]{cls}") for n in range(moves)]
        out.append(f"D3/6'24\nT-30.00\nPSplit\nSFood\n$-10.00\nS[Savings]{cls}\n$-20.00")
        into.append(_row("Split", "20.00", f"[Checking]{cls}", "3/6'24"))
        both = [_qif(*out, savings=tuple(into))]
        contents = both if files == 1 else [_qif(*out), _qif(savings=tuple(into))]
        made = [_again(seeded, content) for content in contents]
        assert sum(result["transfers_created"] for result in made) == moves + 1
        assert _balances() == {
            "assets.checking": Decimal(-50 * moves - 30),
            "assets.savings": Decimal(50 * moves + 20),
        }
        items = _ok(seeded.get("/transactions"))["items"]
        moved = [[t["name"] for t in item["tags"]] for item in items if item["is_transfer"]]
        assert moved == [["Trip"] if cls else []] * (moves + 1)
        for content in contents:
            _adds_nothing(seeded, content)

    @pytest.mark.parametrize("cls", ["", "/Trip"])
    def test_each_register_in_its_own_file(self, seeded: TestClient, cls: str) -> None:
        out, into = OUT.replace("/Trip", cls), INTO.replace("/Trip", cls)
        for content in (out, into, out, into):
            _send(seeded, content)
        both = {"assets.checking": Decimal("-50"), "assets.savings": Decimal("50")}
        assert _balances() == both
        assert _ok(seeded.get("/transactions"))["total"] == 1

    def test_the_other_register_completes_a_side_left_out_before(self, seeded: TestClient) -> None:
        """Left out first, then mapped with its register in the file."""
        out = _row("To savings", "-50.00", "[Savings]/Trip")
        _send(seeded, _qif(out), **ONLY_CHECKING)
        got = _again(seeded, _qif(out, savings=(_row("In", "50.00", "[Checking]/Work"),)))
        assert got["completed_transfers"] == 1
        both = {"assets.checking": Decimal("-50"), "assets.savings": Decimal("50")}
        assert _balances() == both


_MOVE = st.tuples(
    st.sampled_from(["Cafe", "Shop"]),
    st.sampled_from(["5.00", "8.00"]),
    st.integers(1, 2),  # the day
    st.sampled_from(["Food", "[Savings]", "[Visa]", "[Checking]", ""]),
    st.sampled_from(["/Trip", "/Trip:Work", "/Work"]),
    st.booleans(),  # a line of a split
    st.sampled_from(["with it", "missing", "its own file"]),  # the other side
)
_MARKED_MOVE = st.tuples(
    st.sampled_from(["5.00", "8.00"]),
    st.integers(1, 2),  # the day
    st.sampled_from(["Food", "[Savings]"]),
    st.booleans(),  # a line of a split
    st.sampled_from(["with it", "missing", "its own file"]),  # the other side
    # Marked in the first file, and by the second: this side, the other side.
    *[st.booleans()] * 4,
)
VISA = "assets.visa"


class TestAnyFile:
    @settings(
        max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(
        moves=st.lists(_MOVE, min_size=1, max_size=6),
        cutoffs=st.fixed_dictionaries(
            {},
            optional={
                "Checking": st.just("2024-01-02"),
                "Savings": st.sampled_from(["2024-01-02", "2023-01-01"]),
            },
        ),
        visa=st.sampled_from(["mapped", "left out", "not named"]),
        later=st.booleans(),
    )
    def test_the_same_files_again(
        self,
        client: TestClient,
        migrated_engine: Any,
        moves: list[Any],
        cutoffs: dict[str, str],
        visa: str,
        later: bool,
    ) -> None:
        """Every transfer has a class. Imported before tags, the same files
        again add nothing; ``later``: the registers in a file of their own
        arrive after, and no balance differs from before tags."""
        reset_db(migrated_engine)
        assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        _accounts(client)
        client.post("/accounts", json={"name": "Visa", "type": "checking", "path": VISA})
        # Nothing merges, so the balances show what was booked.
        _ok(client.put("/config", json={"auto_match": "recommend"}))
        checking: list[str] = []
        here: dict[str, list[str]] = {"Savings": [], "Visa": []}
        apart: dict[str, list[str]] = {"Savings": [], "Visa": []}
        for payee, amount, day, label, cls, split, other in moves:
            when = f"1/{day}'24"
            if split:
                rest = "2.00" if amount == "5.00" else "5.00"
                checking.append(
                    f"D{when}\nT-{amount}\nP{payee}\nS{label}{cls}\n$-3.00\nSHome\n$-{rest}"
                )
            else:
                checking.append(_row(payee, f"-{amount}", label + cls, when))
            if label in ("[Savings]", "[Visa]") and other != "missing":
                side = _row(payee, "3.00" if split else amount, "[Checking]" + cls, when)
                (here if other == "with it" else apart)[label[1:-1]].append(side)

        def content(registers: dict[str, list[str]]) -> str:
            return "".join(
                f"!Account\nN{name}\nTBank\n^\n!Type:Bank\n" + "".join(f"{r}\n^\n" for r in rows)
                for name, rows in registers.items()
                if rows
            )

        files = [content({"Checking": checking, **here}), content(apart)]
        accounts: dict[str, str | None] = {**ACCOUNTS, "Visa": VISA}
        if visa == "left out":
            accounts["Visa"] = None
        elif visa == "not named" and not here["Visa"] and not apart["Visa"]:
            del accounts["Visa"]
        extra = {
            "account_map": accounts,
            "account_options": {name: {"cutoff": day} for name, day in cutoffs.items()},
        }
        files = [file for file in files if file]
        with before_tags():
            for file in files[:1] if later else files:
                _send(client, file, **extra)
        if later and len(files) == 2:
            _again(client, files[1], **extra)
            got = _balances()
            reset_db(migrated_engine)
            assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
            _accounts(client)
            client.post("/accounts", json={"name": "Visa", "type": "checking", "path": VISA})
            _ok(client.put("/config", json={"auto_match": "recommend"}))
            with before_tags():
                for file in files:
                    _send(client, file, **extra)
            assert got == _balances()
        else:
            for file in files:
                _adds_nothing(client, file, **extra)

    @settings(
        max_examples=14, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(moves=st.lists(_MARKED_MOVE, min_size=1, max_size=5))
    def test_marks_post_what_they_posted_before(
        self, client: TestClient, migrated_engine: Any, moves: list[Any]
    ) -> None:
        """Imported before tags, then again with more rows marked cleared: both
        readers end with the same balances, posted and uncleared."""

        def files(then: bool) -> list[str]:
            # A marked row in each: an account without a mark says nothing.
            own = ["D1/1'24\nT-1.00\nPMark\nLFood\nC*"]
            here = ["D1/1'24\nT1.00\nPMark\nLFood\nC*"]
            apart = ["D1/1'24\nT2.00\nPMark\nLFood\nC*"]
            for n, (amount, day, label, split, other, first, second, its, later) in enumerate(
                moves
            ):
                when = f"1/{day}'24"
                mark = "\nC*" if first or (then and second) else ""
                if split:
                    rest = "2.00" if amount == "5.00" else "5.00"
                    lines = f"S{label}/Trip\n$-3.00\nSHome\n$-{rest}"
                    own.append(f"D{when}\nT-{amount}\nPP{n}\n{lines}{mark}")
                else:
                    own.append(_row(f"P{n}", f"-{amount}", f"{label}/Trip", when) + mark)
                if label == "[Savings]" and other != "missing":
                    side = _row(f"Q{n}", "3.00" if split else amount, "[Checking]/Trip", when)
                    mark = "\nC*" if its or (then and later) else ""
                    (here if other == "with it" else apart).append(side + mark)
            return [_qif(*own, savings=tuple(here)), _qif(savings=tuple(apart))]

        ends = []
        for reader in (nullcontext, before_tags):
            reset_db(migrated_engine)
            assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
            _accounts(client)
            _ok(client.put("/config", json={"auto_match": "recommend"}))
            with before_tags():
                for content in files(False):
                    _send(client, content)
            with reader():
                for content in files(True):
                    _send(client, content)
            ends.append((_balances(), _balances("posted", "expected")))
        assert ends[0] == ends[1]
