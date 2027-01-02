# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A tag somebody took off a transaction stays off (issue #1728): no rule, no
schedule and no match puts it back, whatever happened to the transaction, the
tag or the audit log since. Putting it on again is a person's to do.

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import audit, db, tags
from purser.feed import reconcile
from purser.models import Transaction, TransactionTagOff
from tests.conftest import today
from tests.test_feed import feed_env, harness  # noqa: F401
from tests.test_memos import CHECKING, DINING, GROCERIES, _ok, _row, seeded  # noqa: F401
from tests.test_tags import _line, _line_tags, _names, _of, _put, _split, tagged  # noqa: F401
from tests.test_tags_rules import LODGE, Feed, _apply, _rule, feed  # noqa: F401
from tests.test_tags_rules import _line as _feed_line
from tests.test_tags_schedules import _bank, _match, _read, _schedule, _unmatch, _upcoming

GYM = "example gym"
LINES = [_line(GROCERIES, "-40.00", tags=["Maine"]), _line(DINING, "-20.00")]
BARE = [_line(GROCERIES, "-40.00", tags=[]), _line(DINING, "-20.00")]


def _tag_id(client: TestClient, name: str) -> str:
    return next(str(t["id"]) for t in _ok(client.get("/tags")) if t["name"] == name)


def _merge(client: TestClient, tag: str, into: str) -> None:
    _ok(client.post(f"/tags/{_tag_id(client, tag)}/merge", json={"into": _tag_id(client, into)}))


def _occurrences(client: TestClient, sid: str) -> list[str]:
    return [str(row["transaction_id"]) for row in _upcoming(client, sid)]


def _change_many(client: TestClient, row: str, **change: list[str]) -> None:
    body = {"transaction_ids": [row], **change}
    _ok(client.post("/transactions/selection/tags", json=body))


def _enter(client: TestClient, row: str) -> str:
    return str(_ok(client.post(f"/expected/{row}/enter"))["transaction_id"])


def _kept_off(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.scalar(text("SELECT count(*) FROM transaction_tags_off")) or 0


class TestARule:
    def _tagged_then_off(self, client: TestClient, engine: Engine) -> tuple[str, str]:
        bank = _bank(client, engine)
        rule = _rule(client, "Maine", text=GYM)
        assert _apply(client, rule, dry_run=False)["tagged"] == 1
        _ok(_put(client, bank))
        return bank, rule

    def test_it_stays_off_when_the_audit_log_is_pruned(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        _, rule = self._tagged_then_off(tagged, migrated_engine)
        audit.prune_expired(datetime.now(UTC) + timedelta(days=4000))
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0

    def test_putting_it_on_again_ends_it(self, tagged: TestClient, migrated_engine: Engine) -> None:
        bank, rule = self._tagged_then_off(tagged, migrated_engine)
        _ok(_put(tagged, bank, "Maine"))
        assert _kept_off(migrated_engine) == 0
        _change_many(tagged, bank, remove=["Maine"])
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0
        _change_many(tagged, bank, add=["Maine"])
        assert _kept_off(migrated_engine) == 0

    def test_it_follows_a_merge_and_goes_with_a_delete(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        _, rule = self._tagged_then_off(tagged, migrated_engine)
        _merge(tagged, "Maine", "Vacation")
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0
        _ok(tagged.delete(f"/tags/{_tag_id(tagged, 'Vacation')}"))
        assert _kept_off(migrated_engine) == 0

    def test_a_merge_leaves_the_tag_a_transaction_has(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        bank, _ = self._tagged_then_off(tagged, migrated_engine)
        _ok(_put(tagged, bank, "Vacation"))
        _merge(tagged, "Maine", "Vacation")
        assert _of(tagged, bank) == ["Vacation"] and _kept_off(migrated_engine) == 0

    def test_a_merge_keeps_a_persons_choice_over_a_carried_one(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        """Maine is off the bank transaction, and a match says Vacation is."""
        bank, _ = self._tagged_then_off(tagged, migrated_engine)
        payment = _occurrences(tagged, _schedule(tagged, "Vacation"))[0]
        _ok(_put(tagged, payment))
        match = _match(tagged, payment, bank)
        _merge(tagged, "Maine", "Vacation")
        _unmatch(tagged, match)
        rule = _rule(tagged, "Vacation", text=GYM)
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0

    def test_a_match_does_not_bring_it_back(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        bank, _ = self._tagged_then_off(tagged, migrated_engine)
        _match(tagged, _occurrences(tagged, _schedule(tagged, "Maine"))[0], bank)
        assert _of(tagged, bank) == []

    @pytest.mark.parametrize("what", ["delete", "merge"])
    def test_a_tag_cannot_go_while_a_rule_puts_it_on(
        self,
        tagged: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
        what: str,
    ) -> None:
        """The delete or the merge waits for the run, which used to fail on it."""
        bank = _bank(tagged, migrated_engine)
        rule = _rule(tagged, "Maine", text=GYM)
        maine, vacation = (uuid.UUID(_tag_id(tagged, n)) for n in ("Maine", "Vacation"))
        refused: list[str] = []
        read = tags._off

        def other_session(session: Any, ids: Any) -> Any:
            try:
                with db.get_sessionmaker().begin() as other:
                    other.execute(text("SET LOCAL lock_timeout = '300ms'"))
                    if what == "delete":
                        tags.remove(other, maine, token_id=None)
                    else:
                        tags.merge(other, maine, into_id=vacation, token_id=None)
            except Exception as exc:
                refused.append(str(exc))
            return read(session, ids)

        monkeypatch.setattr(tags, "_off", other_session)
        assert _apply(tagged, rule, dry_run=False)["tagged"] == 1
        assert len(refused) == 1 and "lock timeout" in refused[0]
        assert _of(tagged, bank) == ["Maine"]


class TestAMatch:
    def test_a_match_to_another_payment_does_not_bring_it_back(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        first, second, *_ = _occurrences(tagged, _schedule(tagged, "Maine"))
        bank = _bank(tagged, migrated_engine)
        match = _match(tagged, first, bank)
        _ok(_put(tagged, bank))
        _unmatch(tagged, match)
        _match(tagged, second, bank)
        assert _of(tagged, bank) == []

    def test_a_wrong_match_undone_leaves_the_payment_its_tags(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        payment = _occurrences(tagged, _schedule(tagged, "Maine"))[0]
        wrong, right = (_bank(tagged, migrated_engine) for _ in range(2))
        match = _match(tagged, payment, wrong)
        _ok(_put(tagged, wrong))
        reopened = _unmatch(tagged, match)
        assert _of(tagged, reopened) == ["Maine"]
        _match(tagged, reopened, right)
        assert _of(tagged, right) == ["Maine"]

    def test_what_is_taken_off_the_payment_later_is_not_off_the_bank_row(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        payment = _occurrences(tagged, _schedule(tagged, "Maine"))[0]
        bank = _bank(tagged, migrated_engine)
        reopened = _unmatch(tagged, _match(tagged, payment, bank))
        _ok(_put(tagged, reopened))
        rule = _rule(tagged, "Maine", text=GYM)
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 1

    def test_what_was_taken_off_the_payment_is_off_the_bank_row_while_matched(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        payment = _occurrences(tagged, _schedule(tagged, "Maine"))[0]
        _ok(_put(tagged, payment))
        rule = _rule(tagged, "Maine", text=GYM)
        match = _match(tagged, payment, _bank(tagged, migrated_engine))
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0
        _unmatch(tagged, match)
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 1

    def test_the_posted_copy_of_a_pending_row_inherits_it(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        pending = _bank(tagged, migrated_engine, status="pending")
        rule = _rule(tagged, "Maine", text=GYM)
        assert _apply(tagged, rule, dry_run=False)["tagged"] == 1
        _ok(_put(tagged, pending))
        posted = _bank(tagged, migrated_engine)
        with db.get_sessionmaker().begin() as session:
            row, successor = (session.get(Transaction, uuid.UUID(i)) for i in (pending, posted))
            assert row is not None and successor is not None
            reconcile.void_pending(session, row, successor=successor)
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0

    @pytest.mark.parametrize(
        "written",
        [BARE, [_line(GROCERIES, "-35.00", tags=[]), _line(DINING, "-25.00")]],
        ids=["the tag alone", "the amounts too"],
    )
    @pytest.mark.parametrize("enter", [False, True])
    def test_a_lines_tag_stays_off_when_matched_again(
        self, tagged: TestClient, migrated_engine: Engine, enter: bool, written: list[Any]
    ) -> None:
        payment = _occurrences(tagged, _schedule(tagged, category=None, lines=LINES))[0]
        if enter:
            payment = _enter(tagged, payment)
        bank = _bank(tagged, migrated_engine)
        match = _match(tagged, payment, bank)
        assert _line_tags(tagged, bank)[GROCERIES] == ["Maine"]
        _ok(_split(tagged, bank, *written))
        assert _line_tags(tagged, bank)[GROCERIES] == []
        _match(tagged, _unmatch(tagged, match), bank)
        assert _line_tags(tagged, bank)[GROCERIES] == []
        # Back on a line, by a person, it is no longer off.
        _ok(_split(tagged, bank, *LINES))
        assert _kept_off(migrated_engine) == 0


class TestMovedToALine:
    """Somebody put the tag on one line of the split and took it off the
    whole: it is off the transaction, and it stays on that line."""

    def test_the_posted_copy_keeps_it(self, feed: Feed) -> None:
        client = feed.client
        _rule(client, "Maine")
        for name, path in (("Groceries", GROCERIES), ("Dining", DINING)):
            client.post(
                "/categories", json={"name": name, "type": "category_expense", "path": path}
            )
        (row,) = feed.brings(_feed_line(1, pending=True)).values()
        assert _names(row["tags"]) == ["Maine"]
        lines = [_line(GROCERIES, "-50.00", tags=["Maine"]), _line(DINING, "-31.00")]
        _ok(_split(client, row["id"], *lines))
        _ok(_put(client, row["id"]))
        rows = feed.brings({**_feed_line(1), "id": "other", "description": f"{LODGE} 7"})
        (posted,) = [r for r in rows.values() if r["status"] == "posted"]
        assert _names(posted["tags"]) == []
        assert _line_tags(client, posted["id"]) == {GROCERIES: ["Maine"], DINING: []}

    def test_a_matched_manual_split_keeps_it_and_gets_it_back(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        entry = _row(tagged, "pending", tags=["Maine"], amount="-60.00", date=today().isoformat())
        _ok(_split(tagged, entry, *LINES))
        _ok(_put(tagged, entry))
        bank = _bank(tagged, migrated_engine)
        match = _match(tagged, entry, bank)
        assert (_of(tagged, bank), _line_tags(tagged, bank)[GROCERIES]) == ([], ["Maine"])
        reopened = _unmatch(tagged, match)
        assert (_of(tagged, reopened), _line_tags(tagged, reopened)[GROCERIES]) == ([], ["Maine"])

    @pytest.mark.parametrize("amount", ["-60.00", "-40.00"])
    def test_a_matched_entered_payment_keeps_it(
        self, tagged: TestClient, migrated_engine: Engine, amount: str
    ) -> None:
        """At -40.00 only the tagged line is left, and the transaction has it."""
        lines = [
            _line(GROCERIES, "-40.00", tags=[]),
            _line(DINING, "-20.00", takes_difference=True),
        ]
        extra = {"on_difference": "line", "amount_match": "any"}
        sid = _schedule(tagged, "Maine", category=None, lines=lines, **extra)
        payment = _enter(tagged, _occurrences(tagged, sid)[0])
        lines[0]["tags"] = ["Maine"]
        _ok(_split(tagged, payment, *lines))
        _ok(_put(tagged, payment))
        bank = _bank(tagged, migrated_engine, amount=amount)
        match = _match(tagged, payment, bank)
        if amount == "-60.00":
            assert (_of(tagged, bank), _line_tags(tagged, bank)[GROCERIES]) == ([], ["Maine"])
        else:
            assert _of(tagged, bank) == ["Maine"]
        reopened = _unmatch(tagged, match)
        assert _of(tagged, bank) == []
        assert (_of(tagged, reopened), _line_tags(tagged, reopened)[GROCERIES]) == ([], ["Maine"])

    def test_a_wrong_match_undone_leaves_the_entry_its_lines_tag(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        entry = _row(tagged, "pending", date=today().isoformat(), amount="-60.00")
        _ok(_split(tagged, entry, *LINES))
        bank = _bank(tagged, migrated_engine)
        _ok(_put(tagged, bank, "Maine"))
        _ok(_put(tagged, bank))
        match = _match(tagged, entry, bank)
        assert _line_tags(tagged, bank)[GROCERIES] == []
        assert _line_tags(tagged, _unmatch(tagged, match))[GROCERIES] == ["Maine"]


class TestTheSchedule:
    def test_a_tag_dropped_and_given_again_stays_off_the_payment(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "Maine", "Vacation")
        payment = _occurrences(tagged, sid)[1]
        _ok(_put(tagged, payment, "Vacation"))
        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Vacation"]}))
        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Maine", "Vacation"]}))
        assert _of(tagged, payment) == ["Vacation"]

    def test_payments_planned_again_start_with_the_schedules(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "Maine")
        row = _upcoming(tagged, sid)[1]
        _ok(_put(tagged, row["transaction_id"]))
        _ok(tagged.patch(f"/schedules/{sid}", json={"category": DINING}))
        again = {r["occurrence_date"]: r for r in _upcoming(tagged, sid)}[row["occurrence_date"]]
        assert _names(again["tags"]) == ["Maine"]

    def test_a_matched_payment_shows_its_bank_transactions_tags(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        sid = _schedule(tagged, "Maine")
        bank = _bank(tagged, migrated_engine)
        _match(tagged, _occurrences(tagged, sid)[0], bank)
        _ok(_put(tagged, bank, "Vacation"))
        _ok(tagged.patch(f"/transactions/{bank}", json={"category": DINING}))  # a correction
        (matched,) = _read(tagged, sid)["matched_instances"]
        assert _names(matched["tags"]) == ["Vacation"]


class TestOneLineLeft:
    """The bank charged only the tagged line: the other line takes the
    difference and falls to zero, so no split is left to carry the tag."""

    LINES = (
        _line(GROCERIES, "-40.00", tags=["Maine"]),
        _line(DINING, "-20.00", takes_difference=True),
    )

    def _split_schedule(self, client: TestClient, **extra: Any) -> str:
        body = {"on_difference": "line", "amount_match": "any", "lines": list(self.LINES)}
        return _schedule(client, category=None, **{**body, **extra})

    def _flat(self, client: TestClient, row: str) -> tuple[bool, str, list[str]]:
        (item,) = [i for i in _ok(client.get("/transactions"))["items"] if i["id"] == row]
        return not item["split_lines"], item["category_path"], _names(item["tags"])

    def test_entered(self, tagged: TestClient) -> None:
        payment = _occurrences(tagged, self._split_schedule(tagged))[0]
        _ok(tagged.patch(f"/transactions/{payment}", json={"amount": "-40.00"}))
        entered = _enter(tagged, payment)
        assert self._flat(tagged, entered) == (True, GROCERIES, ["Maine"])

    def test_an_entered_split_matched_and_undone(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        payment = _enter(tagged, _occurrences(tagged, self._split_schedule(tagged))[0])
        bank = _bank(tagged, migrated_engine, amount="-40.00")
        match = _match(tagged, payment, bank)
        assert self._flat(tagged, bank) == (True, GROCERIES, ["Maine"])
        changes = _ok(tagged.get(f"/transactions/{bank}/history"))["changes"]
        assert ("Tags carried over", "Maine, from the schedule “Example Gym”") in {
            (c["label"], c["detail"]) for c in changes
        }
        reopened = _unmatch(tagged, match)
        assert _of(tagged, bank) == []
        assert _line_tags(tagged, reopened)[GROCERIES] == ["Maine"]
        # Taken off by a person, the next match leaves it off.
        match = _match(tagged, reopened, bank)
        _ok(_put(tagged, bank))
        _match(tagged, _unmatch(tagged, match), bank)
        assert self._flat(tagged, bank) == (True, GROCERIES, [])

    def test_the_split_card(self, tagged: TestClient, migrated_engine: Engine) -> None:
        """A planned split that comes down to one line is asked about."""
        sid = self._split_schedule(tagged)
        bank = _bank(tagged, migrated_engine, amount="-40.00")
        match = _match(tagged, _occurrences(tagged, sid)[0], bank)
        (card,) = [s for s in _ok(tagged.get("/suggestions")) if s["kind"] == "split"]
        assert len(card["draft"]["lines"]) == 1
        _ok(tagged.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"}))
        assert self._flat(tagged, bank) == (True, GROCERIES, ["Maine"])
        _unmatch(tagged, match)
        assert _of(tagged, bank) == []


class TestAProposedSchedule:
    def _card(self, client: TestClient, *names: str) -> str:
        _schedule(client, *names, propose=True)
        (card,) = [s for s in _ok(client.get("/suggestions")) if s["kind"] == "schedule"]
        assert card["draft"]["tags"] == list(names)
        return str(card["id"])

    def _accept(self, client: TestClient, card: str, **body: Any) -> list[str]:
        _ok(client.post(f"/suggestions/{card}/decide", json={"decision": "accept", **body}))
        (schedule,) = _ok(client.get("/schedules"))
        return _names(schedule["tags"])

    @pytest.mark.parametrize(
        ("how", "left"),
        [("rename", ["Coast", "Vacation"]), ("merge", ["Vacation"]), ("delete", ["Vacation"])],
    )
    def test_it_follows_its_tags(self, tagged: TestClient, how: str, left: list[str]) -> None:
        card, maine = self._card(tagged, "Maine", "Vacation"), _tag_id(tagged, "Maine")
        if how == "rename":
            _ok(tagged.patch(f"/tags/{maine}", json={"name": "Coast"}))
        elif how == "merge":
            _merge(tagged, "Maine", "Vacation")
        else:
            _ok(tagged.delete(f"/tags/{maine}"))
        (shown,) = [s for s in _ok(tagged.get("/suggestions")) if s["id"] == card]
        assert shown["draft"]["tags"] == left
        assert self._accept(tagged, card) == left

    def test_its_only_tag_deleted_leaves_none(self, tagged: TestClient) -> None:
        card = self._card(tagged, "Maine")
        _ok(tagged.delete(f"/tags/{_tag_id(tagged, 'Maine')}"))
        assert self._accept(tagged, card) == []

    def test_edited_names_win(self, tagged: TestClient) -> None:
        card = self._card(tagged, "Maine")
        assert self._accept(
            tagged, card, decision="edit_then_accept", edits={"tags": ["Work expense"]}
        ) == ["Work expense"]


def test_a_purge_forgets_what_was_taken_off(tagged: TestClient, migrated_engine: Engine) -> None:
    with db.get_sessionmaker().begin() as session:
        gone = uuid.uuid4()
        maine = uuid.UUID(_tag_id(tagged, "Maine"))
        session.add(TransactionTagOff(stable_id=gone, tag_id=maine))
        session.flush()
        tags.forget(session, [gone])
    assert _kept_off(migrated_engine) == 0


def test_history_names_a_schedule_as_bills_and_income_does(tagged: TestClient) -> None:
    """Its payee, a transfer's receiving account, else its category: never
    the memo, which the payment's own description is."""

    def detail(**extra: Any) -> str:
        sid = _schedule(tagged, "Maine", memo="Lake house electricity", **extra)
        row = _occurrences(tagged, sid)[0]
        changes = _ok(tagged.get(f"/transactions/{row}/history"))["changes"]
        return next(str(c["detail"]) for c in changes if c["label"] == "Tag added")

    assert detail(payee="City Power & Light") == "Maine, by the schedule “City Power & Light”"
    assert detail(payee=None) == "Maine, by the schedule “Groceries”"
    to_savings = {"category": None, "payee": None, "counterparty_account": "assets.savings"}
    assert detail(**to_savings) == "Maine, by the schedule “Transfer to Savings”"
    paid_in = {**to_savings, "amount": "60.00"}
    assert detail(**paid_in) == "Maine, by the schedule “Transfer to Checking”"
