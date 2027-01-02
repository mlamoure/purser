"""A file import brings tags (issue #1728, decision 520): a QIF class and a
Quicken for Mac tag. Synthetic data only; money as Decimal strings."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from purser import db, tags
from purser.core import qif as core_qif
from purser.core import quicken_mac
from purser.models import PostingTag, Transaction, TransactionTag
from tests.conftest import ADMIN_SETUP, reset_db
from tests.quicken_store import Line, QuickenStore
from tests.test_qif import _seed_feed_flat
from tests.test_quicken_import import post as quicken
from tests.test_tags import _audits, _change, _tag

ACCOUNTS = {"Checking": "assets.checking", "Savings": "assets.savings"}


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _accounts(client: TestClient) -> TestClient:
    for name, path in ACCOUNTS.items():
        client.post("/accounts", json={"name": name, "type": "checking", "path": path})
    return client


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    return _accounts(admin_client)


def _qif(*checking: str, savings: tuple[str, ...] = (), lists: str = "") -> str:
    """Each row is ``D…`` without its caret."""
    out = lists
    for name, rows in (("Checking", checking), ("Savings", savings)):
        if rows:
            out += f"!Account\nN{name}\nTBank\n^\n!Type:Bank\n"
            out += "".join(f"{row}\n^\n" for row in rows)
    return out


def _row(payee: str, amount: str, label: str, day: str = "3/5'24") -> str:
    return f"D{day}\nT{amount}\nP{payee}\nL{label}"


def _send(client: TestClient, content: str, *, preview: bool = False, **extra: Any) -> Any:
    request = {"content": content, "account_map": ACCOUNTS, **extra}
    return _ok(client.post(f"/import/qif{'/preview' if preview else ''}", json=request))


def _tx(client: TestClient, payee: str) -> dict[str, Any]:
    """The one live transaction of ``payee`` in Checking."""
    params = {"q": payee, "account": ACCOUNTS["Checking"]}
    (found,) = _ok(client.get("/transactions", params=params))["items"]
    return dict(_ok(client.get(f"/transactions/{found['id']}")))


def _names(client: TestClient, payee: str) -> list[str]:
    return [t["name"] for t in _tx(client, payee)["tags"]]


def _lines(client: TestClient, payee: str) -> dict[str, list[str]]:
    lines = _tx(client, payee)["split"]["lines"]
    return {line["target"]: [t["name"] for t in line["tags"]] for line in lines}


def _list(client: TestClient) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in _ok(client.get("/tags"))}


def _size() -> tuple[int, int, int]:
    """Transactions, tags on transactions, tags on lines."""
    with db.get_sessionmaker()() as session:
        rows, own, lines = (
            session.scalar(select(func.count()).select_from(table)) or 0
            for table in (Transaction, TransactionTag, PostingTag)
        )
    return rows, own, lines


@contextmanager
def before_tags() -> Iterator[None]:
    """Imports read a class as Purser did before tags: part of the category's
    name, so ``[Savings]/Trip`` was no transfer either."""

    def old(label: str) -> Any:
        return (*core_qif.parse_category_label(label), ())

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(core_qif, "parse_label", old)
        yield


class TestTheForms:
    @pytest.mark.parametrize(
        ("label", "read"),
        [
            ("Food:Dining/Trip", ("Food:Dining", None, ("Trip",))),
            ("Food / Summer  trip ", ("Food", None, ("Summer trip",))),
            ("/Trip", (None, None, ("Trip",))),
            ("[Savings]/Trip", (None, "Savings", ("Trip",))),
            # Several tags of one line: inferred, see parse_label.
            ("Food/Trip:Work", ("Food", None, ("Trip", "Work"))),
            ("Food/Trip:trip::Work", ("Food", None, ("Trip", "Work"))),
            # A comma and a second slash are part of the name.
            ("Food/Trip, Work", ("Food", None, ("Trip, Work",))),
            ("Food/Trip/Work", ("Food", None, ("Trip/Work",))),
            # A slash inside the brackets is the account's.
            ("[Savings/Joint]", (None, "Savings/Joint", ())),
            ("[Savings/Joint]/Trip", (None, "Savings/Joint", ("Trip",))),
            ("Food/", ("Food", None, ())),
            ("Food:Dining", ("Food:Dining", None, ())),
            ("Food/Tr\0ip", ("Food", None, ("Trip",))),
            ("", (None, None, ())),
        ],
    )
    def test_a_label(self, label: str, read: object) -> None:
        assert core_qif.parse_label(label) == read

    @pytest.mark.parametrize("header", ["Class", "Tag"])
    def test_the_list_gives_descriptions_and_no_account(self, header: str) -> None:
        parsed = core_qif.parse(
            f"!Type:{header}\nNTrip\nDTwo weeks in May\n^\nNWork\n^\n"
            + _qif(_row("Cafe", "-5.00", "Food/Trip"))
        )
        assert parsed.tag_descriptions == {"Trip": "Two weeks in May"}
        assert [name for name, _ in parsed.accounts] == ["Checking"]


class TestQif:
    def test_a_class_is_a_tag_on_each_kind_of_row(self, seeded: TestClient) -> None:
        _tag(seeded, "work", color="rust", description="Mine")
        content = _qif(
            _row("Cafe", "-5.00", "Food:Dining/Trip"),
            _row("Kiosk", "-3.00", "/Trip"),
            _row("Hotel", "-90.00", "Lodging/TRIP:Work"),
            _row("To savings", "-50.00", "[Savings]/Trip"),
            "D3/6'24\nT-30.00\nPShop\nL--Split--\nSFood/Trip\n$-10.00\nSHome\n$-8.00\n"
            "SGifts/Work\n$-12.00",
            "D3/7'24\nT-20.00\nPPart moved\nSFood/Trip\n$-15.00\nS[Savings]/Work\n$-5.00",
            savings=(
                _row("Opening Balance", "100.00", "[Savings]/Fund", "1/1'24"),
                _row("To savings", "50.00", "[Checking]/Trip"),
                _row("Part moved", "5.00", "[Checking]/Work", "3/7'24"),
            ),
            lists="!Type:Class\nNtrip\nDTwo weeks in May\n^\nNWork\nDNot this one\n^\nNUnused\n^\n",
        )
        told = [
            {"name": "Fund", "transactions": 1, "created": True},
            {"name": "Trip", "transactions": 6, "created": True},
            {"name": "work", "transactions": 3, "created": False},
        ]
        before = _size()
        preview = _send(seeded, content, preview=True)
        assert preview["tags"] == told
        assert "food.dining_trip" not in str(preview["category_details"])
        assert _size() == before and set(_list(seeded)) == {"work"}

        result = _send(seeded, content)
        assert result["tags"] == told
        assert result["transfers_created"] == 2
        assert _names(seeded, "Cafe") == ["Trip"]
        assert _tx(seeded, "Cafe")["category_path"] == "expenses.food.dining"
        assert _names(seeded, "Kiosk") == ["Trip"]
        assert _names(seeded, "Hotel") == ["Trip", "work"]
        assert _names(seeded, "To savings") == ["Trip"]
        assert _lines(seeded, "Shop") == {
            "expenses.food": ["Trip"],
            "expenses.home": [],
            "expenses.gifts": ["work"],
        }
        assert _names(seeded, "Shop") == []

        listed = _list(seeded)
        assert set(listed) == {"Fund", "Trip", "work"}  # not the list's unused one
        assert (listed["work"]["color"], listed["work"]["description"]) == ("rust", "Mine")
        assert (listed["Fund"]["color"], listed["Fund"]["description"]) == ("grey", None)
        assert (listed["Trip"]["color"], listed["Trip"]["description"]) == (
            "blue",
            "Two weeks in May",
        )

    def test_a_split_left_with_one_category_line_has_its_tag(self, seeded: TestClient) -> None:
        _send(
            seeded, _qif("D3/7'24\nT-20.00\nPMoved\nSFood/Trip\n$-15.00\nS[Savings]/Work\n$-5.00")
        )
        found = _ok(seeded.get("/transactions", params={"q": "Moved"}))["items"]
        tags = {item["is_transfer"]: [t["name"] for t in item["tags"]] for item in found}
        assert tags == {False: ["Trip"], True: ["Work"]}

    def test_history_says_the_file_brought_it(self, seeded: TestClient) -> None:
        _send(seeded, _qif(_row("Cafe", "-5.00", "Food/Trip")))
        change = _change(seeded, _tx(seeded, "Cafe")["id"])
        assert (change["label"], change["detail"]) == ("Tag added", "Trip, from the imported file")
        (audit,) = _audits("transaction.tags")
        assert audit["after"]["source"] == "import"

    def test_a_csv_category_with_a_slash_stays_one_category(self, seeded: TestClient) -> None:
        content = "Date,Payee,Amount,Category\n2024-03-05,Cafe,-5.00,Food/Trip\n"
        request = {"content": content, "account_map": {"__default__": ACCOUNTS["Checking"]}}
        assert _ok(seeded.post("/import/csv", json=request))["tags"] == []
        assert _list(seeded) == {}

    @pytest.mark.parametrize("first", [0x0430, 0x4E00, 0x20000])
    def test_a_name_too_long_for_a_tag_refuses_the_file(
        self, seeded: TestClient, first: int
    ) -> None:
        """Characters of two, three and four bytes. Nothing repeats in a name
        (a repeated character would be stored short), so the longest one
        allowed is the largest there is."""
        name = "".join(chr(first + n * 7 % 20_011) for n in range(501))
        longest = _qif(_row("Cafe", "-5.00", f"Food/{name[:500]}"))
        content = _qif(_row("Shop", "-5.00", f"Food/{name}"))
        for path in ("/import/qif/preview", "/import/qif"):
            refused = seeded.post(path, json={"content": content, "account_map": ACCOUNTS})
            assert refused.status_code == 422
            assert "line 6: a tag's name is longer than 500 characters" in refused.text
        assert (_list(seeded), _size()) == ({}, (0, 0, 0))
        _send(seeded, longest, preview=True)
        _send(seeded, longest)
        assert len(_list(seeded)) == 1

    def test_a_nul_is_left_out(self, seeded: TestClient) -> None:
        content = _qif(
            _row("Cafe", "-5.00", "Food/Tr\0ip"), lists="!Type:Class\nNTrip\nDTwo\0 weeks\n^\n"
        )
        _send(seeded, content, preview=True)
        _send(seeded, content)
        assert _list(seeded)["Trip"]["description"] == "Two weeks"

    def test_the_tag_list_is_held_only_to_add_to_it(
        self, seeded: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An import can take minutes, and nobody could make a tag meanwhile."""
        locked, lock = [], tags.lock
        monkeypatch.setattr(tags, "lock", lambda session: (locked.append(1), lock(session)))
        _send(seeded, _qif(_row("Cafe", "-5.00", "Food/Trip")))
        assert len(locked) == 1
        _send(seeded, _qif(_row("Shop", "-6.00", "Food/TRIP"), _row("Bar", "-7.00", "Food")))
        assert len(locked) == 1
        assert _names(seeded, "Shop") == ["Trip"]

    def test_a_saved_map_that_names_a_category_with_its_class(self, seeded: TestClient) -> None:
        """Both answers say which entries do nothing."""
        food = {"name": "Food", "type": "category_expense", "path": "expenses.food"}
        assert seeded.post("/accounts", json=food).status_code == 201
        saved = {"Food": "expenses.food", "Food/Trip": "expenses.food", "Auto": "expenses.food"}
        content = _qif(_row("Cafe", "-5.00", "Food/Trip"))
        told = {
            "code": "category_map_unmatched",
            "count": 2,
            "message": "2 name(s) in category_map match no category in the file, so they do "
            "nothing: 'Food/Trip', 'Auto'. In a QIF file what follows a slash is a tag: name "
            "the category without it.",
        }
        for preview in (True, False):
            assert _send(seeded, content, preview=preview, category_map=saved)["warnings"] == [told]
        used = {"Food": "expenses.food"}
        assert _send(seeded, content, preview=True, category_map=used)["warnings"] == []


CLASSED = _qif(
    _row("Cafe", "-5.00", "Food:Dining/Trip"),
    _row("Cafe", "-5.00", "Food:Dining/Trip"),
    _row("To savings", "-50.00", "[Savings]/Trip"),
    "D3/6'24\nT-30.00\nPShop\nSFood/Trip\n$-10.00\nSGifts/Work\n$-12.00\nS[Savings]/Work\n$-8.00",
    savings=(
        _row("To savings", "50.00", "[Checking]/Trip"),
        _row("From the shop", "8.00", "[Checking]/Work", "3/6'24"),
    ),
)


class TestAgain:
    """Importing a file again: nothing is added and nothing there changes."""

    def test_the_same_file_twice(self, seeded: TestClient) -> None:
        _send(seeded, CLASSED)
        # A tag taken off and a tag deleted stay so.
        row = _tx(seeded, "To savings")["id"]
        _ok(seeded.put(f"/transactions/{row}/tags", json={"tags": []}))
        _ok(seeded.delete(f"/tags/{_list(seeded)['Work']['id']}"))
        size, tags = _size(), _list(seeded)
        assert set(tags) == {"Trip"}
        preview = _send(seeded, CLASSED, preview=True)
        assert (preview["new_transactions"], preview["tags"]) == (0, [])
        again = _send(seeded, CLASSED)
        assert (again["new_transactions"], again["tags"]) == (0, [])
        assert (_size(), _list(seeded)) == (size, tags)

    def test_a_file_imported_before_tags(self, seeded: TestClient) -> None:
        """Its rows keep the category they got and get no tag, also those with
        a class on a transfer, which were ordinary rows on both sides."""
        with before_tags():
            first = _send(seeded, CLASSED)
        assert first["transfers_created"] == 0
        assert {"expenses.food.dining_trip"} <= set(first["categories_created"])
        size, category = _size(), _tx(seeded, "Shop")["split"]["lines"][0]["target"]
        preview = _send(seeded, CLASSED, preview=True)
        assert (preview["new_transactions"], preview["tags"]) == (0, [])
        again = _send(seeded, CLASSED)
        assert (again["new_transactions"], again["tags"], again["categories_created"]) == (
            0,
            [],
            [],
        )
        assert _size() == size and size[1:] == (0, 0) and _list(seeded) == {}
        assert _tx(seeded, "Shop")["split"]["lines"][0]["target"] == category

    def test_new_rows_in_a_longer_export_have_their_tags(self, seeded: TestClient) -> None:
        old, new = _row("Cafe", "-5.00", "Food/Trip"), _row("Bakery", "-7.00", "Food/Trip")
        with before_tags():
            _send(seeded, _qif(old))
        result = _send(seeded, _qif(old, new))
        assert result["tags"] == [{"name": "Trip", "transactions": 1, "created": True}]
        assert (_names(seeded, "Cafe"), _names(seeded, "Bakery")) == ([], ["Trip"])

    def test_the_other_side_of_a_transfer_arrives_later(self, seeded: TestClient) -> None:
        """The transfer is new and takes in the row that was there: its tags,
        the tags of the side that is new, and not what somebody took off."""
        content = _qif(
            _row("To savings", "-50.00", "[Savings]/Trip:Fund"),
            savings=(_row("To savings", "50.00", "[Checking]/Trip:Work"),),
        )
        later = {"account_options": {"Savings": {"cutoff": "2024-01-01"}}}
        assert _send(seeded, content, **later)["one_leg_transfers"] == 1
        row = _tx(seeded, "To savings")["id"]
        assert _names(seeded, "To savings") == ["Fund", "Trip"]
        _tag(seeded, "Mine")
        _ok(seeded.put(f"/transactions/{row}/tags", json={"tags": ["Fund", "Mine"]}))
        assert _send(seeded, content)["completed_transfers"] == 1
        assert _names(seeded, "To savings") == ["Fund", "Mine", "Work"]

    def test_the_bank_s_side_joins_with_the_tag(self, seeded: TestClient) -> None:
        """A row the import's own pass pairs with one the bank sent."""
        _seed_feed_flat(
            account_path="assets.savings",
            when=date(2024, 3, 5),
            tag="1728",
            amount="50.00",
            description="ACH CREDIT",
        )
        result = _send(
            seeded,
            _qif(
                _row("To savings", "-50.00", "[Savings]/Trip"),
                savings=(_row("To savings", "50.00", "[Checking]/Trip"),),
            ),
            account_options={"Savings": {"cutoff": "2024-01-01"}},
        )
        assert result["transfers_auto_linked"] == 1
        (found,) = _ok(seeded.get("/transactions", params={"tag": "Trip"}))["items"]
        assert found["is_transfer"]


_LABELS = st.sampled_from(["Food", "Gifts", "[Savings]", ""])
_CLASSES = st.sampled_from(["", "/Trip", "/trip", "/Trip:Work", "/Work"])
# (payee, amount, day, label); few values, so many rows are alike.
_FILE_ROW = st.tuples(
    st.sampled_from(["Cafe", "Shop"]), st.sampled_from(["5.00", "8.00"]), st.integers(1, 2), _LABELS
)


class TestTheIdentity:
    @settings(
        max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(
        rows=st.lists(
            st.tuples(_FILE_ROW, _CLASSES, _CLASSES, st.booleans()), min_size=1, max_size=7
        ),
        classes_before_tags=st.booleans(),
    )
    def test_a_class_is_no_part_of_it(
        self, client: TestClient, migrated_engine: Any, rows: list[Any], classes_before_tags: bool
    ) -> None:
        """A file, then the same rows with other classes: nothing is added,
        whether a class was read as a tag or as part of the category."""
        reset_db(migrated_engine)
        assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        _accounts(client)

        def content(position: int) -> str:
            checking, savings = [], []
            for (payee, amount, day, label), *classes, split in rows:
                mark, when = label + classes[position], f"1/{day}'24"
                if split:
                    checking.append(
                        f"D{when}\nT-{amount}\nP{payee}\nS{mark}\n$-3.00\nSHome\n"
                        f"$-{'2.00' if amount == '5.00' else '5.00'}"
                    )
                else:
                    checking.append(_row(payee, f"-{amount}", mark, when))
                if label == "[Savings]":
                    back = "[Checking]" + classes[position]
                    savings.append(_row(payee, "3.00" if split else amount, back, when))
            return _qif(*checking, savings=tuple(savings))

        if classes_before_tags:
            with before_tags():
                _send(client, content(0))
        else:
            _send(client, content(0))
        size, tags = _size(), _list(client)
        again = _send(client, content(1))
        assert (again["new_transactions"], again["tags"]) == (0, [])
        assert (_size(), _list(client)) == (size, tags)


class TestQuickenForMac:
    """Against a synthetic file: the join table is built from the structure of
    a real one, and no real file with tagged transactions has been read."""

    def _store(self, path: Path) -> QuickenStore:
        store = QuickenStore(path)
        checking, savings = store.add_account("Checking"), store.add_account("Savings", "SAVINGS")
        food, gifts = store.add_category("Food"), store.add_category("Gifts")
        trip = store.add_user_tag("Trip", description="Two weeks in May")
        work, hidden = store.add_user_tag("Work"), store.add_user_tag("Old car", hidden=True)
        store.add_user_tag("Unused")
        day = date(2024, 3, 5)
        _, (cafe,) = store.row(checking, day, "-5.00", payee="Cafe", category=food)
        store.tag(cafe, trip, hidden)
        _, (shop, other) = store.row(
            checking,
            day,
            "-30.00",
            payee="Shop",
            lines=[Line("-18.00", food), Line("-12.00", gifts)],
        )
        store.tag(shop, trip)
        store.tag(other, work)
        store.row(checking, day, "-9.00", payee="Plain", category=food)
        _, (out,) = store.row(checking, day, "-50.00", payee="Moved")
        _, (into,) = store.row(savings, day, "50.00", payee="Moved")
        store.link(out, into)
        store.tag(out, trip)
        # A tag of one of Quicken's own rules, whose key is also a line's.
        for line in range(1, 6):
            store.tag_rule(line, work)
        # A pair whose line is gone.
        store.sql(f"INSERT INTO Z_7USERTAGS VALUES (9999, {work})")
        return store

    def test_tags_come_with_their_descriptions(self, seeded: TestClient, tmp_path: Path) -> None:
        path = self._store(tmp_path / "data").close()
        request = {"account_map": ACCOUNTS}
        told = [
            {"name": "Old car", "transactions": 1, "created": True},
            {"name": "Trip", "transactions": 3, "created": True},
            {"name": "Work", "transactions": 1, "created": True},
        ]
        preview = _ok(quicken(seeded, path, request, preview=True))
        assert preview["tags"] == told
        assert "tags_not_found" not in {w["code"] for w in preview["warnings"]}
        assert _ok(quicken(seeded, path, request))["tags"] == told
        assert _names(seeded, "Cafe") == ["Old car", "Trip"]
        assert _lines(seeded, "Shop") == {"expenses.food": ["Trip"], "expenses.gifts": ["Work"]}
        assert (_names(seeded, "Shop"), _names(seeded, "Plain")) == ([], [])
        assert _names(seeded, "Moved") == ["Trip"]
        listed = _list(seeded)
        assert {n: (t["color"], t["description"]) for n, t in listed.items()} == {
            "Old car": ("grey", None),
            "Trip": ("blue", "Two weeks in May"),
            "Work": ("teal", None),
        }
        size = _size()
        again = _ok(quicken(seeded, path, request))
        assert (again["new_transactions"], again["tags"]) == (0, [])
        assert (_size(), _list(seeded)) == (size, listed)

    @pytest.mark.parametrize(
        "change",
        [
            "DROP TABLE Z_7USERTAGS",
            "ALTER TABLE Z_7USERTAGS RENAME TO Z_7TAGS",
            "ALTER TABLE Z_7USERTAGS RENAME COLUMN Z_23USERTAGS TO ZOTHER",
            "DELETE FROM Z_PRIMARYKEY WHERE Z_NAME = 'UserTag'",
            "DELETE FROM Z_PRIMARYKEY WHERE Z_NAME = 'CashFlowTransactionEntry'",
        ],
    )
    def test_a_file_that_keeps_them_otherwise_imports_without(
        self, seeded: TestClient, tmp_path: Path, change: str
    ) -> None:
        store = self._store(tmp_path / "data")
        store.sql(change)
        result = _ok(quicken(seeded, store.close(), {"account_map": ACCOUNTS}))
        assert (result["imported"], result["transfers_created"], result["tags"]) == (3, 1, [])
        (warning,) = [w for w in result["warnings"] if w["code"] == "tags_not_found"]
        assert warning["message"].startswith("Tags were not found")
        assert _list(seeded) == {}

    def test_a_file_without_tags_says_nothing(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.sql("DROP TABLE Z_7USERTAGS")
        assert quicken_mac.read(store.close()).notes == set()

    @pytest.mark.parametrize(
        "definition",
        [
            "CREATE VIRTUAL TABLE Z_7USERTAGS USING fts5(a)",
            "CREATE TABLE Z_7USERTAGS (Z_7CASHFLOWTRANSACTIONENTRIES INTEGER,"
            " Z_23USERTAGS INTEGER GENERATED ALWAYS AS (1))",
        ],
    )
    def test_the_table_is_checked_as_the_others_are(self, tmp_path: Path, definition: str) -> None:
        store = self._store(tmp_path / "data")
        store.sql("DROP TABLE Z_7USERTAGS")
        store.sql(definition)
        with pytest.raises(quicken_mac.QuickenFileError, match="not a Quicken for Mac data file"):
            quicken_mac.read(store.close())

    def test_the_numbers_are_the_file_s(self, tmp_path: Path) -> None:
        """Another version's entity numbers give the table other names."""
        store = self._store(tmp_path / "data")
        for statement in (
            "UPDATE Z_PRIMARYKEY SET Z_ENT = 116 WHERE Z_NAME = 'CashFlowTransactionEntry'",
            "UPDATE Z_PRIMARYKEY SET Z_ENT = 177 WHERE Z_NAME = 'UserTag'",
            "UPDATE ZTAG SET Z_ENT = 177 WHERE Z_ENT = 23",
            "CREATE TABLE Z_116USERTAGS (Z_116CASHFLOWTRANSACTIONENTRIES INTEGER,"
            " Z_177USERTAGS INTEGER)",
            "INSERT INTO Z_116USERTAGS SELECT * FROM Z_7USERTAGS",
            "DROP TABLE Z_7USERTAGS",
        ):
            store.sql(statement)
        read = quicken_mac.read(store.close())
        rows = {
            row.payee: [line.tags for line in row.lines] for row in read.transactions["Checking"]
        }
        assert rows["Cafe"] == [("Old car", "Trip")]
        assert rows["Shop"] == [("Trip",), ("Work",)]

    def test_a_name_too_long_for_a_tag_refuses_the_file(self, tmp_path: Path) -> None:
        for length, refused in ((500, False), (501, True)):
            store = self._store(tmp_path / f"data{length}")
            store.add_user_tag("\N{CJK UNIFIED IDEOGRAPH-4E00}" * length)
            path = store.close()
            if refused:
                with pytest.raises(quicken_mac.QuickenFileError, match="longer than 500 char"):
                    quicken_mac.read(path)
            else:
                quicken_mac.read(path)
