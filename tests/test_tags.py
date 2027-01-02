# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Tags on transactions and split lines (issue #1728, decision 510).

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import json
import threading
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from purser import db, tags
from purser.models import AuditLog, PostingTag, Transaction, TransactionTag
from tests.conftest import today
from tests.test_matching import _imported
from tests.test_memos import (  # noqa: F401 (fixture re-export)
    CHECKING,
    DINING,
    GROCERIES,
    SAVINGS,
    _labels,
    _ok,
    _register,
    _row,
    _rows,
    _token,
    seeded,
)


def _tag(client: TestClient, name: str, **extra: Any) -> dict[str, Any]:
    return dict(_ok(client.post("/tags", json={"name": name, **extra})))


@pytest.fixture
def tagged(seeded: TestClient) -> TestClient:
    for name in ("Maine", "Work expense", "Vacation"):
        _tag(seeded, name)
    return seeded


def _names(found: list[dict[str, Any]]) -> list[str]:
    return [t["name"] for t in found]


def _of(client: TestClient, tx: str) -> list[str]:
    return _names(_ok(client.get(f"/transactions/{tx}"))["tags"])


def _put(client: TestClient, tx: str, *names: str) -> Any:
    return client.put(f"/transactions/{tx}/tags", json={"tags": list(names)})


def _split(client: TestClient, tx: str, *lines: dict[str, Any], **extra: Any) -> Any:
    return client.put(f"/transactions/{tx}/split", json={"lines": list(lines), **extra})


def _review(client: TestClient, tx: str, edit: dict[str, Any]) -> str:
    """Preview and save a reviewed edit; its id."""
    view = _ok(client.post(f"/transactions/{tx}/edit-preview", json=edit))
    approved = {"preview_token": view["preview_token"], "retry_key": str(uuid.uuid4())}
    saved = _ok(client.post(f"/transactions/{tx}/edit-apply", json={**edit, **approved}))
    return str(saved["edit_id"])


def _line(category: str, amount: str, **extra: Any) -> dict[str, Any]:
    return {"category": category, "amount": amount, **extra}


def _line_tags(client: TestClient, tx: str) -> dict[str, list[str]]:
    lines = _ok(client.get(f"/transactions/{tx}"))["split"]["lines"]
    return {line["target"]: _names(line["tags"]) for line in lines}


def _change(client: TestClient, tx: str) -> dict[str, Any]:
    return dict(_ok(client.get(f"/transactions/{tx}/history"))["changes"][0])


def _audits(action: str) -> list[dict[str, Any]]:
    with db.get_sessionmaker()() as session:
        rows = session.scalars(
            select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.seq)
        )
        return [a.before_after or {} for a in rows]


class TestTheList:
    def test_a_new_tag_takes_the_next_color(self, seeded: TestClient) -> None:
        made = [_tag(seeded, f"Trip {n}")["color"] for n in range(9)]
        assert made == [*tags.COLORS, tags.COLORS[0]]
        assert _tag(seeded, "Chosen", color="pink")["color"] == "pink"

    def test_a_deleted_tags_color_is_next(self, seeded: TestClient) -> None:
        first = _tag(seeded, "First")
        _tag(seeded, "Second")
        _ok(seeded.delete(f"/tags/{first['id']}"))
        assert _tag(seeded, "Third")["color"] == first["color"]

    def test_a_name_is_unique_without_regard_to_case(self, seeded: TestClient) -> None:
        made = _tag(seeded, "  Work   expense ", description=" Paid back ")
        assert (made["name"], made["description"]) == ("Work expense", "Paid back")
        for refused in (
            seeded.post("/tags", json={"name": "WORK EXPENSE"}),
            seeded.patch(f"/tags/{_tag(seeded, 'Other')['id']}", json={"name": "work expense"}),
        ):
            assert refused.status_code == 409
            assert refused.json()["detail"] == "There is already a tag named “Work expense”."
        recased = seeded.patch(f"/tags/{made['id']}", json={"name": "Work Expense"})
        assert _ok(recased)["name"] == "Work Expense"

    def test_refusals(self, seeded: TestClient) -> None:
        assert seeded.post("/tags", json={"name": "  "}).status_code == 422
        assert seeded.post("/tags", json={"name": "A", "color": "gold"}).status_code == 422
        gone = uuid.uuid4()
        assert seeded.patch(f"/tags/{gone}", json={"name": "A"}).status_code == 404
        assert seeded.delete(f"/tags/{gone}").status_code == 404
        kept = _tag(seeded, "Kept")["id"]
        assert seeded.post(f"/tags/{gone}/merge", json={"into": kept}).status_code == 404
        assert seeded.post(f"/tags/{kept}/merge", json={"into": str(gone)}).status_code == 422
        assert seeded.post(f"/tags/{kept}/merge", json={"into": kept}).status_code == 422

    def test_an_edit_changes_only_what_it_sends(self, seeded: TestClient) -> None:
        made = _tag(seeded, "Maine", description="The week in July")
        edited = _ok(seeded.patch(f"/tags/{made['id']}", json={"color": "teal"}))
        assert edited == {**made, "color": "teal"}
        cleared = _ok(seeded.patch(f"/tags/{made['id']}", json={"description": None}))
        assert cleared["description"] is None
        _ok(seeded.patch(f"/tags/{made['id']}", json={"color": "teal"}))
        assert len(_audits("tag.update")) == 2  # the repeat wrote nothing

    def test_counts_transactions_once_and_lists_the_most_used_first(
        self, tagged: TestClient
    ) -> None:
        split = _row(tagged, tags=["Maine"])
        _ok(
            _split(
                tagged,
                split,
                _line(GROCERIES, "-20.00", tags=["Maine", "Vacation"]),
                _line(DINING, "-22.10", tags=["Vacation"]),
            )
        )
        _row(tagged, tags=["Vacation"])
        gone = _row(tagged, "pending", tags=["Vacation"])
        _ok(tagged.post(f"/transactions/{gone}/void", json={}))
        posted = _row(tagged, tags=["Vacation"])
        _ok(tagged.post(f"/transactions/{posted}/void", json={}))
        listed = _ok(tagged.get("/tags"))
        assert [(t["name"], t["count"]) for t in listed] == [
            ("Vacation", 2),
            ("Maine", 1),
            ("Work expense", 0),
        ]
        for tag in listed:
            page = _ok(tagged.get("/transactions", params={"tag": tag["id"]}))
            assert page["total"] == tag["count"]


class TestTaggingARow:
    def test_a_manual_transaction_is_created_with_tags(self, tagged: TestClient) -> None:
        tx = _row(tagged, "pending", tags=["work EXPENSE", "maine", "Maine"])
        detail = _ok(tagged.get(f"/transactions/{tx}"))
        assert _names(detail["tags"]) == ["Maine", "Work expense"]
        assert set(detail["tags"][0]) == {"id", "name", "color"}
        (item,) = _register(tagged, status=["pending"])
        assert item["tags"] == detail["tags"] and item["line_tags"] == []
        change = _change(tagged, tx)
        assert (change["label"], change["detail"]) == ("Tags added", "Maine, Work expense")

    def test_an_unknown_name_is_refused_and_writes_nothing(self, tagged: TestClient) -> None:
        rows = _rows()
        body = {
            "account": CHECKING,
            "category": GROCERIES,
            "amount": "-1.00",
            "date": today().isoformat(),
            "tags": ["Mane"],
        }
        refused = tagged.post("/transactions", json=body)
        assert refused.status_code == 422
        assert refused.json()["detail"] == ("There is no tag named “Mane”. The nearest: “Maine”.")
        assert _rows() == rows
        tx = _row(tagged)
        assert _put(tagged, tx, "expense").json()["detail"].endswith("“Work expense”.")
        assert _put(tagged, tx, "Zzz").json()["detail"] == "There is no tag named “Zzz”."
        assert _put(tagged, tx, str(uuid.uuid4())).status_code == 422

    def test_a_posted_row_is_tagged_without_a_correction(self, tagged: TestClient) -> None:
        tx = _row(tagged)
        rows = _rows()
        assert _names(_ok(_put(tagged, tx, "Maine"))["tags"]) == ["Maine"]
        _ok(_put(tagged, tx, "Maine"))  # a repeat writes nothing
        _ok(_put(tagged, tx, "Vacation", "Work expense"))
        assert _ok(tagged.patch(f"/transactions/{tx}", json={"tags": []}))["tags"] == []
        assert _rows() == rows
        assert _labels(tagged, tx)[:3] == ["Tags removed", "Tags changed", "Tag added"]
        assert len(_audits("transaction.tags")) == 3
        history = _ok(tagged.get(f"/transactions/{tx}/history"))["changes"]
        assert history[1]["detail"] == "Added Vacation, Work expense; removed Maine"
        assert history[1]["actor"] is not None

    def test_the_tags_stay_through_a_correction(self, tagged: TestClient) -> None:
        tx = _row(tagged, tags=["Maine"])
        corrected = _ok(tagged.patch(f"/transactions/{tx}", json={"category": DINING}))
        assert corrected["id"] == tx and _names(corrected["tags"]) == ["Maine"]
        both = {"amount": "-43.00", "tags": ["Vacation"]}
        assert _names(_ok(tagged.patch(f"/transactions/{tx}", json=both))["tags"]) == ["Vacation"]
        (item,) = _register(tagged)
        assert _names(item["tags"]) == ["Vacation"]

    def test_a_voided_row_takes_none_and_keeps_its_own(self, tagged: TestClient) -> None:
        tx = _row(tagged, tags=["Maine"])
        _ok(tagged.post(f"/transactions/{tx}/void", json={}))
        _ok(tagged.post(f"/transactions/{tx}/restore", json={}))
        assert _of(tagged, tx) == ["Maine"]
        pending = _row(tagged, "pending")
        _ok(tagged.post(f"/transactions/{pending}/void", json={}))
        assert _put(tagged, pending, "Maine").status_code in (404, 422)

    def test_a_transfer_takes_tags(self, tagged: TestClient) -> None:
        body = {
            "from_account": CHECKING,
            "to_account": SAVINGS,
            "amount": "100.00",
            "date": today().isoformat(),
            "tags": ["Vacation"],
        }
        made = _ok(tagged.post("/transactions/transfer", json=body))
        assert _names(made["tags"]) == ["Vacation"]

    def test_writing_needs_the_write_scope(self, tagged: TestClient) -> None:
        tx = _row(tagged)
        made = tagged.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        reader = TestClient(tagged.app)
        reader.headers["Authorization"] = f"Bearer {_ok(made)['token']}"
        assert reader.get("/tags").status_code == 200
        state = reader.post("/transactions/selection/tags/state", json={"transaction_ids": [tx]})
        assert state.status_code == 200
        tag = _ok(reader.get("/tags"))[0]["id"]
        for refused in (
            reader.post("/tags", json={"name": "New"}),
            reader.patch(f"/tags/{tag}", json={"name": "New"}),
            reader.post(f"/tags/{tag}/merge", json={"into": tag}),
            reader.delete(f"/tags/{tag}"),
            reader.put(f"/transactions/{tx}/tags", json={"tags": []}),
            reader.post("/transactions/selection/tags", json={"transaction_ids": [tx]}),
        ):
            assert refused.status_code == 403


class TestSplitLines:
    def _tagged_split(self, client: TestClient, **extra: Any) -> str:
        tx = _row(client, **extra)
        _ok(
            _split(
                client,
                tx,
                _line(GROCERIES, "-20.00", memo="Snacks", tags=["Maine"]),
                _line(DINING, "-22.10"),
            )
        )
        return tx

    def test_a_line_has_its_own_tags(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged, tags=["Vacation"])
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}
        (item,) = _register(tagged)
        assert (_names(item["tags"]), _names(item["line_tags"])) == (["Vacation"], ["Maine"])
        assert {x["target"]: _names(x["tags"]) for x in item["split_brief"]} == {
            GROCERIES: ["Maine"],
            DINING: [],
        }
        labels = _labels(tagged, tx)
        assert "Tag added" in labels
        details = [c["detail"] for c in _ok(tagged.get(f"/transactions/{tx}/history"))["changes"]]
        assert "Maine on a split line" in details

    def test_tags_alone_write_no_correction(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged)
        rows = _rows()
        lines = (
            _line(GROCERIES, "-20.00", memo="Snacks", tags=[]),
            _line(DINING, "-22.10", tags=["Vacation", "Maine"]),
        )
        dry = _ok(_split(tagged, tx, *lines, dry_run=True))
        assert [_names(line["tags"]) for line in dry["lines"]] == [[], ["Maine", "Vacation"]]
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}
        saved = _ok(_split(tagged, tx, *lines))
        assert saved["replaces_id"] is None and _rows() == rows
        assert _line_tags(tagged, tx) == {GROCERIES: [], DINING: ["Maine", "Vacation"]}
        assert _change(tagged, tx)["label"] == "Tags changed"

    def test_an_app_that_knows_no_tags_keeps_them(self, tagged: TestClient) -> None:
        """A released app sends the lines without ``tags``: each keeps those
        of the line it replaces, whatever else about it changed."""
        tx = self._tagged_split(tagged)
        rows = _rows()
        _ok(
            _split(
                tagged,
                tx,
                _line(DINING, "-12.10"),
                _line(GROCERIES, "-30.00", memo="More snacks"),
            )
        )
        assert _rows() == rows + 2
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}

    def test_a_manual_pending_split_keeps_them_in_place(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged, status="pending")
        _ok(_split(tagged, tx, _line(GROCERIES, "-10.00"), _line(DINING, "-32.10")))
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}

    def test_they_stay_through_a_correction(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged)
        _review(tagged, tx, {"date": (today() - timedelta(days=4)).isoformat()})
        assert _line_tags(tagged, tx)[GROCERIES] == ["Maine"]

    def test_a_line_that_changes_category_keeps_them_by_its_amount(
        self, tagged: TestClient
    ) -> None:
        tx = self._tagged_split(tagged)
        _ok(_split(tagged, tx, _line(f"[{SAVINGS}]", "-20.00"), _line(DINING, "-22.10")))
        assert _line_tags(tagged, tx) == {f"[{SAVINGS}]": ["Maine"], DINING: []}
        # A new target with a new amount is another line.
        _ok(_split(tagged, tx, _line(GROCERIES, "-10.00"), _line(DINING, "-32.10")))
        assert _line_tags(tagged, tx) == {GROCERIES: [], DINING: []}

    def test_a_tag_moved_between_lines_of_one_category_is_in_history(
        self, tagged: TestClient
    ) -> None:
        tx = _row(tagged)

        def save(first: list[str], second: list[str], amount: str = "-20.00") -> tuple[str, str]:
            lines = (
                _line(GROCERIES, amount, tags=first),
                _line(GROCERIES, "-22.10", tags=second),
            )
            _ok(_split(tagged, tx, *lines))
            change = _change(tagged, tx)
            return change["label"], change["detail"]

        save(["Maine"], [])
        rows = _rows()
        assert save([], ["Maine"]) == ("Tag moved", "Maine to another split line")
        assert save(["Vacation"], ["Maine"]) == ("Tag added", "Vacation on a split line")
        assert save(["Maine"], ["Vacation"]) == (
            "Tags moved",
            "Maine, Vacation to other split lines",
        )
        assert save(["Vacation"], ["Work expense"]) == (
            "Tags changed",
            "Added Work expense on a split line; moved Vacation to another split line; "
            "removed Maine on a split line",
        )
        assert _rows() == rows
        (line, _) = _audits("transaction.tags")[-1]["after"]["lines"]
        assert line["line"] == GROCERIES and line["amount"] in ("20.0000", "22.1000")

    def test_removing_the_split_removes_them(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged, tags=["Vacation"])
        _ok(tagged.delete(f"/transactions/{tx}/split"))
        detail = _ok(tagged.get(f"/transactions/{tx}"))
        assert (_names(detail["tags"]), detail["line_tags"]) == (["Vacation"], [])
        assert _ok(tagged.get("/transactions", params={"tag": "Maine"}))["total"] == 0

    def test_the_bank_row_that_settles_a_line_leaves_its_tags(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        tx = _row(tagged)
        lines = (
            _line(GROCERIES, "-30.10", tags=["Maine"]),
            _line(f"[{SAVINGS}]", "-12.00", tags=["Vacation"]),
        )
        _ok(_split(tagged, tx, *lines))
        bank = _imported(tagged, migrated_engine, SAVINGS, "12.00", today())
        settled = (
            _line(GROCERIES, "-30.10"),
            _line(f"[{SAVINGS}]", "-12.00", backing_ids=[bank]),
        )
        _ok(_split(tagged, tx, *settled))
        held = {GROCERIES: ["Maine"], f"[{SAVINGS}]": ["Vacation"]}
        assert _line_tags(tagged, tx) == held
        # A settled split goes through the reviewed edit: tags alone, then a line.
        rows = _rows()
        _ok(
            _split(
                tagged,
                tx,
                _line(GROCERIES, "-30.10", tags=[]),
                _line(f"[{SAVINGS}]", "-12.00"),
            )
        )
        assert _rows() == rows
        assert _line_tags(tagged, tx) == {GROCERIES: [], f"[{SAVINGS}]": ["Vacation"]}
        _ok(
            _split(
                tagged,
                tx,
                _line(GROCERIES, "-10.10"),
                _line(DINING, "-20.00", tags=["Work expense"]),
                _line(f"[{SAVINGS}]", "-12.00"),
            )
        )
        assert _line_tags(tagged, tx) == {
            GROCERIES: [],
            DINING: ["Work expense"],
            f"[{SAVINGS}]": ["Vacation"],
        }

    def test_a_reviewed_edit_keeps_and_sets_them(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged)
        edit = {
            "amount": "-50.00",
            "lines": [
                _line(GROCERIES, "-20.00", memo="Snacks"),
                _line(DINING, "-30.00", tags=["Vacation"]),
            ],
        }
        saved = _review(tagged, tx, edit)
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: ["Vacation"]}
        _ok(tagged.post(f"/transactions/edits/{saved}/undo"))
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}

    def test_undoing_a_reviewed_edit_is_refused_once_a_line_is_tagged(
        self, tagged: TestClient
    ) -> None:
        """As it is for a line's memo: the undo would lose what was put on since."""
        tx = self._tagged_split(tagged)
        saved = _review(tagged, tx, {"date": (today() - timedelta(days=4)).isoformat()})
        lines = (
            _line(GROCERIES, "-20.00", memo="Snacks"),
            _line(DINING, "-22.10", tags=["Vacation"]),
        )
        _ok(_split(tagged, tx, *lines))
        refused = tagged.post(f"/transactions/edits/{saved}/undo")
        assert refused.status_code == 409, refused.text
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: ["Vacation"]}

    def test_undoing_a_reviewed_edit_says_which_tags_it_took_back(self, tagged: TestClient) -> None:
        tx = self._tagged_split(tagged)
        lines = [
            _line(GROCERIES, "-20.00", memo="Snacks", tags=["Maine"]),
            _line(DINING, "-22.10", memo="Lunch", tags=["Vacation"]),
        ]
        saved = _review(tagged, tx, {"lines": lines})
        audits = len(_audits("transaction.tags"))
        _ok(tagged.post(f"/transactions/edits/{saved}/undo"))
        assert _line_tags(tagged, tx) == {GROCERIES: ["Maine"], DINING: []}
        assert len(_audits("transaction.tags")) == audits + 1
        history = _ok(tagged.get(f"/transactions/{tx}/history"))["changes"]
        assert ("Tag removed", "Vacation on a split line") in [
            (c["label"], c["detail"]) for c in history
        ]


class TestFollowingARow:
    def test_a_match_gives_the_bank_row_the_tags_and_its_undo_takes_them_off(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        entry = _row(tagged, "expected", tags=["Maine", "Vacation"], date=today().isoformat())
        bank = _imported(tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        _ok(_put(tagged, bank, "Vacation"))
        match = _ok(tagged.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        assert _of(tagged, bank) == ["Maine", "Vacation"]
        assert "Tags carried over" in _labels(tagged, bank)
        _ok(_put(tagged, bank, "Maine", "Vacation", "Work expense"))

        reopened = _ok(tagged.post(f"/matching/{match['id']}/unmatch"))["recreated_expected_id"]
        # What the bank row had before the match, and what was put on since, stay.
        assert _of(tagged, bank) == ["Vacation", "Work expense"]
        assert _of(tagged, reopened) == ["Maine", "Vacation"]
        assert "Carried tags given back" in _labels(tagged, bank)

    def test_a_tag_taken_off_and_put_back_is_the_persons(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        entry = _row(tagged, "expected", tags=["Maine"], date=today().isoformat())
        bank = _imported(tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        match = _ok(tagged.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        _ok(_put(tagged, bank))
        _ok(_put(tagged, bank, "Maine"))
        _ok(tagged.post(f"/matching/{match['id']}/unmatch"))
        assert _of(tagged, bank) == ["Maine"]

    def test_a_matched_split_entry_gives_its_lines_tags(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        entry = _row(tagged, "pending", date=today().isoformat())
        _ok(
            _split(
                tagged,
                entry,
                _line(GROCERIES, "-20.00", tags=["Maine"]),
                _line(DINING, "-22.10"),
            )
        )
        bank = _imported(tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        match = _ok(tagged.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        assert _line_tags(tagged, bank) == {GROCERIES: ["Maine"], DINING: []}
        reopened = _ok(tagged.post(f"/matching/{match['id']}/unmatch"))["recreated_expected_id"]
        assert _ok(tagged.get(f"/transactions/{bank}"))["line_tags"] == []
        assert _line_tags(tagged, reopened) == {GROCERIES: ["Maine"], DINING: []}

    def test_a_line_tagged_since_the_match_goes_back_with_the_lines(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        entry = _row(tagged, "pending", date=today().isoformat())
        lines = (_line(GROCERIES, "-20.00", tags=["Vacation"]), _line(DINING, "-22.10"))
        _ok(_split(tagged, entry, *lines))
        bank = _imported(tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        match = _ok(tagged.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        since = (_line(GROCERIES, "-20.00", tags=[]), _line(DINING, "-22.10", tags=["Maine"]))
        _ok(_split(tagged, bank, *since))
        reopened = _ok(tagged.post(f"/matching/{match['id']}/unmatch"))["recreated_expected_id"]
        assert _ok(tagged.get(f"/transactions/{bank}"))["line_tags"] == []
        assert _line_tags(tagged, reopened) == {GROCERIES: [], DINING: ["Maine"]}

    def test_a_linked_transfer_takes_both_sides_tags(self, tagged: TestClient) -> None:
        outgoing = _row(tagged, amount="-100.00", payee=None, tags=["Vacation"])
        incoming = _row(tagged, account=SAVINGS, amount="100.00", payee=None, tags=["Maine"])
        linked = _ok(
            tagged.post(
                "/matching/confirm-transfer",
                json={"outgoing_id": outgoing, "incoming_id": incoming},
            )
        )
        transfer = linked["merged_transaction_id"]
        assert _of(tagged, transfer) == ["Maine", "Vacation"]
        _ok(tagged.post(f"/transactions/{transfer}/unlink-transfer"))
        assert _of(tagged, outgoing) == ["Vacation"]
        assert _of(tagged, incoming) == ["Maine"]

    def test_the_posted_copy_of_a_pending_row_takes_them_and_an_unmatch_finds_them(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        from purser.feed import reconcile

        entry = _row(tagged, "expected", tags=["Maine"], date=today().isoformat())
        pending = _imported(
            tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GRILL", status="pending"
        )
        _ok(_put(tagged, pending, "Work expense"))
        match = _ok(
            tagged.post("/matching/match", json={"expected_id": entry, "posted_id": pending})
        )
        posted = _imported(tagged, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GRILL 7")
        with db.get_sessionmaker().begin() as session:
            row = session.get(Transaction, uuid.UUID(pending))
            successor = session.get(Transaction, uuid.UUID(posted))
            assert row is not None and successor is not None
            assert row.stable_id != successor.stable_id
            reconcile.void_pending(session, row, successor=successor)
        assert _of(tagged, posted) == ["Maine", "Work expense"]
        _ok(tagged.post(f"/matching/{match['id']}/unmatch"))
        assert _of(tagged, posted) == ["Work expense"]

    def test_a_bank_row_absorbed_into_a_transfer_gives_it_its_tags(
        self, tagged: TestClient, migrated_engine: Any
    ) -> None:
        from purser import ledger, splits, transaction_identity, transfers

        outgoing = _imported(
            tagged, migrated_engine, CHECKING, "-20.00", today() - timedelta(days=2)
        )
        to_savings = {"category": f"[{SAVINGS}]", "tags": ["Vacation"]}
        transfer = _ok(tagged.patch(f"/transactions/{outgoing}", json=to_savings))["id"]
        incoming = _imported(tagged, migrated_engine, SAVINGS, "20.00", today())
        _ok(_put(tagged, incoming, "Maine"))
        with db.get_sessionmaker().begin() as session:
            row = ledger.get_transaction(session, uuid.UUID(incoming))
            head = ledger.get_transaction(
                session, transaction_identity.resolve(session, uuid.UUID(transfer))
            )
            leg = splits.own_leg(row)
            assert leg is not None
            transfers._absorb_row(
                session,
                row=row,
                transfer=head,
                account_id=leg.account_id,
                amount=leg.amount,
                signal="explicit",
                actor_token_id=None,
            )
        assert _of(tagged, transfer) == ["Maine", "Vacation"]

    def test_a_purge_forgets_the_tags_no_row_carries(self, tagged: TestClient) -> None:
        from purser.admin import account_delete

        kept, purged = _row(tagged, tags=["Maine"]), _row(tagged, tags=["Maine"])
        lines = (_line(GROCERIES, "-20.00", tags=["Vacation"]), _line(DINING, "-22.10"))
        _ok(_split(tagged, purged, *lines))
        with db.get_sessionmaker().begin() as session:
            ids = list(
                session.scalars(
                    select(Transaction.id).where(Transaction.stable_id == uuid.UUID(purged))
                )
            )
            account_delete.guarded_delete(session, ids)
        with db.get_sessionmaker()() as session:
            assert [str(s) for s in session.scalars(select(TransactionTag.stable_id))] == [kept]
            assert session.scalar(select(func.count()).select_from(PostingTag)) == 0


class TestTradeCash:
    def test_the_bank_copy_of_trade_cash_takes_its_tags(self, db_session: Any) -> None:
        from purser import ledger
        from tests.test_holdings_cash import _broker, _hold, _symbol, _sync, _weekday_before
        from tests.test_holdings_feed_copy import _sell, _sold

        account = _broker(db_session)
        position = _hold(db_session, account, _symbol(), "100", today() - timedelta(days=40))
        trade = _weekday_before(12)
        event = _sell(db_session, position.id, trade, "20", "50")
        purser_row = ledger.get_transaction(db_session, event.transaction_id)
        tag = tags.create(
            db_session, name="Rebalancing", color=None, description=None, token_id=None
        )
        tags.set_tags(db_session, tx=purser_row, tags=[tag], token_id=None)
        _sync(db_session, account, [_sold("s1", trade + timedelta(days=1), "1000.00")])
        db_session.refresh(purser_row)
        holder = ledger.get_transaction(db_session, purser_row.superseded_by)
        assert holder.stable_id != purser_row.stable_id
        assert tags.tags_for(db_session, [holder]).of(holder) == [tag]


class TestManyAtOnce:
    def _share(self, client: TestClient, ids: list[str]) -> tuple[int, dict[str, int]]:
        body = {"transaction_ids": ids}
        out = _ok(client.post("/transactions/selection/tags/state", json=body))
        return out["count"], {t["name"]: t["count"] for t in out["tags"]}

    def test_a_list_of_rows(self, tagged: TestClient) -> None:
        first, second = _row(tagged, tags=["Vacation"]), _row(tagged)
        split = _row(tagged)
        _ok(
            _split(
                tagged,
                split,
                _line(GROCERIES, "-20.00", tags=["Maine", "Vacation"]),
                _line(DINING, "-22.10"),
            )
        )
        gone = _row(tagged, "pending")
        _ok(tagged.post(f"/transactions/{gone}/void", json={}))
        ids = [first, second, split]
        assert self._share(tagged, [*ids, gone]) == (3, {"Maine": 0, "Vacation": 1})
        rows = _rows()
        out = _ok(
            tagged.post(
                "/transactions/selection/tags",
                json={"transaction_ids": [*ids, gone], "add": ["Maine"], "remove": ["Vacation"]},
            )
        )
        assert (out["changed"], out["count"]) == (3, 3)
        assert [(t["name"], t["count"]) for t in out["tags"]] == [("Maine", 3)]
        assert _rows() == rows
        # On the split itself now, so it covers every line; its line keeps its own.
        assert _of(tagged, split) == ["Maine"]
        assert _line_tags(tagged, split) == {GROCERIES: ["Maine"], DINING: []}
        again = {"transaction_ids": ids, "add": ["Maine"]}
        assert _ok(tagged.post("/transactions/selection/tags", json=again))["changed"] == 0
        change = _change(tagged, first)
        assert (change["label"], change["detail"]) == (
            "Tags changed",
            "Added Maine; removed Vacation",
        )

    def test_its_audit_rows_are_as_any_others(self, tagged: TestClient) -> None:
        ids = [_row(tagged) for _ in range(3)]
        _ok(_put(tagged, ids[0], "Vacation"))
        body = {"transaction_ids": ids, "add": ["Maine"]}
        _ok(tagged.post("/transactions/selection/tags", json=body))
        with db.get_sessionmaker()() as session:
            one, *many = session.scalars(
                select(AuditLog).where(AuditLog.action == "transaction.tags").order_by(AuditLog.seq)
            )
            assert {a.entity_id for a in many} == {uuid.UUID(tx) for tx in ids}
            assert len({a.seq for a in many}) == 3 and len({a.request_id for a in many}) == 1
            for a in many:
                for same in ("actor_token_id", "actor_kind", "kind", "outcome", "data_types"):
                    assert getattr(a, same) == getattr(one, same)
                assert a.detail == one.detail and a.channel == one.channel
                assert a.before_after is not None and a.account_ids == []

    def test_every_row_the_filters_list(self, tagged: TestClient) -> None:
        kept = _row(tagged, category=DINING)
        rows = [_row(tagged) for _ in range(3)]
        out = _ok(
            tagged.post(
                "/transactions/selection/tags",
                params={"category": GROCERIES},
                json={"excluded_ids": [rows[0]], "add": ["Maine"]},
            )
        )
        assert (out["count"], out["changed"]) == (2, 2)
        assert [_of(tagged, tx) for tx in (kept, *rows)] == [[], [], ["Maine"], ["Maine"]]
        # The rows that lose the filter's own tag are still the selection.
        body = {"remove": ["Maine"]}
        out = _ok(tagged.post("/transactions/selection/tags", params={"tag": "maine"}, json=body))
        assert (out["count"], out["changed"], out["tags"]) == (2, 2, [])

    def test_refusals(self, tagged: TestClient) -> None:
        tx = _row(tagged)
        for body, code in (
            ({"transaction_ids": [tx], "add": ["Nope"]}, 422),
            ({"transaction_ids": [str(uuid.uuid4())], "add": ["Maine"]}, 404),
        ):
            assert tagged.post("/transactions/selection/tags", json=body).status_code == code
        assert _of(tagged, tx) == []

    def test_a_tag_both_added_and_removed_ends_on_the_transaction(self, tagged: TestClient) -> None:
        tx = _row(tagged)
        lines = (_line(GROCERIES, "-20.00", tags=["Maine"]), _line(DINING, "-22.10"))
        _ok(_split(tagged, tx, *lines))
        body = {"transaction_ids": [tx], "add": ["Maine"], "remove": ["Maine"]}
        assert _ok(tagged.post("/transactions/selection/tags", json=body))["changed"] == 1
        assert _of(tagged, tx) == ["Maine"]
        assert _line_tags(tagged, tx)[GROCERIES] == []

    def test_a_search_does_not_wait_for_the_write(
        self, tagged: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser.search import textcache

        store = textcache.warm()
        row = _row(tagged)
        _row(tagged, payee="Other Shop")
        free: list[bool] = []
        write = tags.change_many

        def another_search() -> None:
            free.append(store._lock.acquire(timeout=1))
            if free[-1]:
                store._lock.release()

        def watched(*args: Any, **kwargs: Any) -> int:
            other = threading.Thread(target=another_search)
            other.start()
            other.join()
            return write(*args, **kwargs)

        monkeypatch.setattr(tags, "change_many", watched)
        try:
            out = tagged.post(
                "/transactions/selection/tags", params={"q": "grocer"}, json={"add": ["Maine"]}
            )
        finally:
            textcache.reset()
        assert _ok(out)["changed"] == 1 and _of(tagged, row) == ["Maine"]
        assert free == [True]


class TestMergeAndDelete:
    def _spread(self, client: TestClient) -> tuple[str, str, str]:
        """Vacation on a row, with Maine on another, and on a split's line."""
        alone, both = _row(client, tags=["Vacation"]), _row(client, tags=["Vacation", "Maine"])
        split = _row(client)
        lines = (_line(GROCERIES, "-20.00", tags=["Vacation"]), _line(DINING, "-22.10"))
        _ok(_split(client, split, *lines))
        return alone, both, split

    def _id(self, client: TestClient, name: str) -> str:
        return next(str(t["id"]) for t in _ok(client.get("/tags")) if t["name"] == name)

    def test_a_merge_moves_everything_once(self, tagged: TestClient) -> None:
        alone, both, split = self._spread(tagged)
        rows = _rows()
        vacation, maine = self._id(tagged, "Vacation"), self._id(tagged, "Maine")
        merged = _ok(tagged.post(f"/tags/{vacation}/merge", json={"into": maine}))
        assert merged == {"transactions": 3, "schedules": 0, "rules": 0}
        assert _of(tagged, alone) == _of(tagged, both) == ["Maine"]
        assert _line_tags(tagged, split)[GROCERIES] == ["Maine"]
        assert _rows() == rows
        assert {t["name"]: t["count"] for t in _ok(tagged.get("/tags"))} == {
            "Maine": 3,
            "Work expense": 0,
        }
        for tx in (alone, both, split):
            change = _change(tagged, tx)
            assert (change["label"], change["detail"]) == ("Tag merged", "Vacation into Maine")
        (audit,) = _audits("tag.merge")
        assert audit["before"]["name"] == "Vacation" and audit["after"]["transactions"] == 3

    def test_a_delete_takes_it_off_everything(self, tagged: TestClient) -> None:
        alone, both, split = self._spread(tagged)
        rows = _rows()
        deleted = _ok(tagged.delete(f"/tags/{self._id(tagged, 'Vacation')}"))
        assert deleted == {"transactions": 3, "schedules": 0, "rules": 0}
        assert (_of(tagged, alone), _of(tagged, both)) == ([], ["Maine"])
        assert _line_tags(tagged, split)[GROCERIES] == []
        assert _rows() == rows
        for tx in (alone, both, split):
            change = _change(tagged, tx)
            assert (change["label"], change["detail"]) == ("Tag deleted", "Vacation")
        assert len(_audits("tag.delete")) == 1


class TestFindingThem:
    def test_the_filter_and_the_search_text(self, tagged: TestClient) -> None:
        _tag(tagged, "Maine 2026")
        _tag(tagged, "Café trip")
        on_row = _row(tagged, tags=["Maine"])
        on_line = _row(tagged)
        lines = (_line(GROCERIES, "-20.00", tags=["Maine"]), _line(DINING, "-22.10"))
        _ok(_split(tagged, on_line, *lines))
        later = _row(tagged, tags=["Maine 2026"])
        work = _row(tagged, tags=["Work expense", "Café trip"])
        plain = _row(tagged)
        every = {on_row, on_line, later, work, plain}

        def found(**params: Any) -> set[str]:
            return {i["id"] for i in _ok(tagged.get("/transactions", params=params))["items"]}

        for account in ({}, {"account": CHECKING}):
            assert found(tag="maine", **account) == {on_row, on_line}
            assert found(q="tag:maine", **account) == {on_row, on_line}  # the whole name wins
            assert found(q="-tag:maine", **account) == every - {on_row, on_line}
        assert found(q="tag:main") == {on_row, on_line, later}  # as it is typed
        assert found(q='tag:"work expense"') == found(q="tag:work-expense") == {work}
        assert found(q="tag:cafe") == found(q="tags:cafe") == {work}
        assert found(q="tag:maine tag:work") == set()
        assert found(q="tag:nothing") == set()
        assert found(q="-tag:nothing") == every
        assert found(q="tag:") == every
        refused = tagged.get("/transactions", params={"tag": "Mane"})
        assert refused.status_code == 422 and "“Maine”" in refused.json()["detail"]

    def test_the_selections_totals_read_the_filter(self, tagged: TestClient) -> None:
        _row(tagged, tags=["Maine"])
        _row(tagged)
        out = tagged.post("/transactions/selection/totals", params={"tag": "Maine"}, json={})
        assert _ok(out)["totals"] == [{"currency": "USD", "total": "-42.1000"}]


@pytest.mark.parametrize("caller", ["person", "read-write", "write"])
def test_tag_write_replies(seeded: TestClient, caller: str) -> None:
    client = seeded
    if caller != "person":
        scopes = ["write"] if caller == "write" else ["read", "write"]
        client = TestClient(seeded.app)
        client.headers["Authorization"] = f"Bearer {_token(seeded, scopes)}"

    def check(response: Any, expected: bytes) -> None:
        if caller == "write":
            assert (response.status_code, response.content) == (204, b"")
        else:
            assert response.status_code == 200
            assert response.content == expected

    tx = _row(seeded)
    first = _tag(seeded, "First")
    second = _tag(seeded, "Second")
    path = f"/tags/{first['id']}"
    selection = "/transactions/selection/tags?q=grocer"
    check(
        client.post(selection, json={"add": [], "remove": []}), b'{"count":1,"tags":[],"changed":0}'
    )
    put = _put(client, tx, "First")
    assert _of(seeded, tx) == ["First"]
    check(put, seeded.get(f"/transactions/{tx}").content)
    rename = client.patch(path, json={"name": "Trip"})
    assert _of(seeded, tx) == ["Trip"]
    check(rename, json.dumps({**first, "name": "Trip", "count": 1}, separators=(",", ":")).encode())
    share = {"id": second["id"], "name": "Second", "color": second["color"], "count": 1}
    selected = client.post(selection, json={"remove": ["Trip"], "add": ["Second"]})
    assert _of(seeded, tx) == ["Second"]
    check(
        selected,
        json.dumps({"count": 1, "tags": [share], "changed": 1}, separators=(",", ":")).encode(),
    )
    counts = b'{"transactions":1,"schedules":0,"rules":0}'
    check(client.post(f"/tags/{second['id']}/merge", json={"into": first["id"]}), counts)
    assert _of(seeded, tx) == ["Trip"]
    check(client.delete(path), counts)
    assert _of(seeded, tx) == []
    assert _ok(seeded.get("/tags")) == []


@pytest.mark.parametrize("rename", [False, True])
def test_tag_name_limit(seeded: TestClient, rename: bool) -> None:
    tag = _tag(seeded, "x" * 500)
    body = {"name": "y" * 501}
    response = (
        seeded.patch(f"/tags/{tag['id']}", json=body) if rename else seeded.post("/tags", json=body)
    )
    assert response.status_code == 422
    assert "a tag's name is longer than 500 characters" in response.json()["detail"]
    assert _ok(seeded.get("/tags")) == [tag]
