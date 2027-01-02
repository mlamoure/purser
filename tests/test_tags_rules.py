# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Rename rules that add tags (issue #1728): one name from the first match,
tags of every match, on new bank transactions and through apply-history; a tag
a person took off is never put back.

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import today
from tests.test_feed import (  # noqa: F401 (fixture re-export)
    FeedHarness,
    _recent_epoch,
    feed_env,
    harness,
    payload_of,
)
from tests.test_matching import _imported
from tests.test_memos import CHECKING, _ok, _row, _rows, seeded  # noqa: F401
from tests.test_tags import _audits, _change, _names, _of, _put, _tag, tagged  # noqa: F401

LODGE = "EXAMPLE LODGE 42 BAR HARBOR"


def _rule(client: TestClient, *tags: str, text: str = "example lodge", **extra: Any) -> str:
    body = {
        "type": "rename",
        "match_field": "payee_or_description",
        "match_mode": "contains",
        "match_text": text,
        "tags": list(tags),
        "activate": True,
        **extra,
    }
    return str(_ok(client.post("/rules", json=body))["id"])


def _rules(client: TestClient) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in _ok(client.get("/rules"))}


def _apply(client: TestClient, rule: str, **body: Any) -> dict[str, Any]:
    return dict(_ok(client.post(f"/rules/{rule}/apply-history", json=body)))


def _bank(client: TestClient, engine: Engine, payee: str = LODGE, amount: str = "-80.00") -> str:
    return _imported(client, engine, CHECKING, amount, today(), payee)


class Feed:
    """A bank whose next sync brings the rows it is given."""

    def __init__(self, harness: FeedHarness) -> None:
        self.harness, self.client = harness, harness.client
        self.harness.use_payload(payload_of([]))
        self.connection = harness.connect()
        harness.map_new(self.connection, "Demo Checking", CHECKING)
        for name in ("Maine", "Work expense", "Vacation"):
            _tag(self.client, name)

    def brings(self, *rows: dict[str, Any]) -> dict[str, dict[str, Any]]:
        self.harness.use_payload(payload_of(list(rows)))
        self.harness.sync(self.connection)
        items = _ok(self.client.get("/transactions"))["items"]
        return {i["description"] or i["payee"]: i for i in items}


def _line(n: int, description: str = LODGE, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"row-{n}",
        "posted": _recent_epoch(2),
        "amount": f"-8{n}.00",
        "description": description,
        **extra,
    }


@pytest.fixture
def feed(harness: FeedHarness) -> Feed:
    return Feed(harness)


class TestTheRule:
    def test_a_name_tags_or_both(self, tagged: TestClient) -> None:
        both = _rule(tagged, "vacation", "Maine", payee_name="Example Lodge")
        only_tags, only_name = _rule(tagged, "Maine"), _rule(tagged, payee_name="Lodge")
        rules = _rules(tagged)
        assert [_names(rules[r]["tags"]) for r in (both, only_tags, only_name)] == [
            ["Maine", "Vacation"],
            ["Maine"],
            [],
        ]
        assert [rules[r]["payee_name"] for r in (both, only_tags, only_name)] == [
            "Example Lodge",
            None,
            "Lodge",
        ]
        assert set(rules[both]["tags"][0]) == {"id", "name", "color"}
        # Released apps read the action out of this sentence.
        assert rules[both]["action"].endswith('-> payee "Example Lodge", tags "Maine", "Vacation"')
        assert rules[only_tags]["action"].endswith('-> tags "Maine"')

    def test_refusals(self, tagged: TestClient) -> None:
        body = {"type": "rename", "match_field": "payee", "match_mode": "contains"}
        body["match_text"] = "example lodge"
        nothing = tagged.post("/rules", json=body)
        assert nothing.status_code == 422 and "payee_name or tags" in nothing.json()["detail"]
        assert tagged.post("/rules", json={**body, "tags": []}).status_code == 422
        unknown = tagged.post("/rules", json={**body, "tags": ["Mane"]})
        assert unknown.status_code == 422
        assert unknown.json()["detail"] == "There is no tag named “Mane”. The nearest: “Maine”."
        dining = next(c["id"] for c in _ok(tagged.get("/categories")) if "dining" in c["path"])
        wrong = tagged.post(
            "/rules",
            json={**body, "type": "categorize", "category_id": dining, "tags": ["Maine"]},
        )
        assert wrong.status_code == 422 and "tags is for type='rename'" in wrong.json()["detail"]
        assert _rules(tagged) == {}

    def test_an_edit(self, tagged: TestClient) -> None:
        rule = _rule(tagged, "Maine", payee_name="Example Lodge")
        named = _ok(tagged.patch(f"/rules/{rule}", json={"payee_name": "Lodge"}))
        assert _names(named["tags"]) == ["Maine"]
        bare = _ok(tagged.patch(f"/rules/{rule}", json={"payee_name": None}))
        assert (bare["payee_name"], _names(bare["tags"])) == (None, ["Maine"])
        assert tagged.patch(f"/rules/{rule}", json={"tags": []}).status_code == 422
        moved = _ok(tagged.patch(f"/rules/{rule}", json={"tags": ["Vacation"]}))
        assert _names(moved["tags"]) == ["Vacation"]


class TestOnArrival:
    def test_one_name_and_the_tags_of_every_match(self, feed: Feed) -> None:
        first = _rule(feed.client, "Maine", priority=10)
        named = _rule(feed.client, "Vacation", payee_name="Example Lodge", priority=20)
        _rule(feed.client, "Maine", "Vacation", payee_name="Second Name", priority=30)
        _rule(feed.client, "Work expense", text="other inn")
        paused = _rule(feed.client, "Work expense")
        _ok(feed.client.post(f"/rules/{paused}/state", json={"state": "disabled"}))
        # Read on the name the first rule gave as well as on the bank's text.
        (row,) = feed.brings(_line(1)).values()
        assert row["payee"] == "Example Lodge"
        assert _names(row["tags"]) == ["Maine", "Vacation"]
        history = _ok(feed.client.get(f"/transactions/{row['id']}/history"))["changes"]
        said = {c["detail"] for c in history if c["label"] == "Tag added"}
        assert len(said) == 2 and all("by the rule “" in s for s in said)
        # One rule answers for each tag, the first that matched.
        by = {
            a["after"]["rule_id"]: [t["name"] for t in a["after"]["tags"]]
            for a in _audits("transaction.tags")
        }
        assert by == {first: ["Maine"], named: ["Maine", "Vacation"]}
        applied = {i: r["applied_count"] for i, r in _rules(feed.client).items()}
        assert applied[first] == applied[named] == 1 and applied[paused] == 0

    def test_a_later_rule_sees_the_shown_name(self, feed: Feed) -> None:
        _rule(feed.client, payee_name="Seaside Stay", priority=10)
        _rule(feed.client, "Maine", text="seaside stay", priority=20)
        _rule(feed.client, "Vacation", text="bar harbor", priority=30)
        (row,) = feed.brings(_line(1)).values()
        assert _names(row["tags"]) == ["Maine", "Vacation"]

    def test_a_tag_taken_off_stays_off_through_every_sync(self, feed: Feed) -> None:
        """Rules run when a bank row arrives, never again on it: not on the
        next sync, and not on the posted copy of a pending row."""
        _rule(feed.client, "Maine", "Vacation")
        (row,) = feed.brings(_line(1, pending=True)).values()
        assert _names(row["tags"]) == ["Maine", "Vacation"]
        _ok(_put(feed.client, row["id"], "Vacation"))
        (again,) = feed.brings(_line(1, pending=True)).values()
        assert _names(again["tags"]) == ["Vacation"]
        posted = feed.brings({**_line(1), "id": "other", "description": f"{LODGE} 7"})
        (row,) = [r for r in posted.values() if r["status"] == "posted"]
        assert _names(row["tags"]) == ["Vacation"]

    def test_a_row_matched_as_it_arrives_has_both(self, feed: Feed) -> None:
        body = {
            "account": CHECKING,
            "once": True,
            "dtstart": today().isoformat(),
            "amount": "-81.00",
            "payee": "Example Lodge",
            "tags": ["Work expense", "Maine"],
            "autopost_policy": "wait_for_match",
        }
        other = {"name": "Travel", "type": "category_expense", "path": "expenses.travel"}
        _ok(feed.client.post("/categories", json=other))
        sid = _ok(feed.client.post("/schedules", json={**body, "category": "expenses.travel"}))[
            "id"
        ]
        _rule(feed.client, "Maine", "Vacation")
        (row,) = [
            r
            for r in feed.brings(_line(1, posted=_recent_epoch(0))).values()
            if r["status"] == "posted"
        ]
        assert _ok(feed.client.get(f"/schedules/{sid}"))["instances"] == []  # matched in the sync
        assert _names(row["tags"]) == ["Maine", "Vacation", "Work expense"]


class TestApplyHistory:
    def test_the_preview_counts_what_apply_tags(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        rows = [_bank(tagged, migrated_engine, amount=f"-{n}.00") for n in range(50, 53)]
        other = _bank(tagged, migrated_engine, payee="SOMEWHERE ELSE")
        _ok(_put(tagged, rows[0], "Maine"))  # has it already
        rule = _rule(tagged, "Maine")
        before = _rows()
        preview = _apply(tagged, rule, dry_run=True)
        assert preview["tagged"] == 2
        assert [_of(tagged, r) for r in rows] == [["Maine"], [], []]
        applied = _apply(tagged, rule, dry_run=False)
        assert applied["tagged"] == 2
        assert [_of(tagged, r) for r in rows] == [["Maine"]] * 3 and _of(tagged, other) == []
        assert _rows() == before  # no correction
        change = _change(tagged, rows[1])
        assert change["label"] == "Tag added" and "Maine, by the rule “" in change["detail"]
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0

    def test_a_tag_a_person_took_off_is_left_off(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        kept, off = (_bank(tagged, migrated_engine, amount=a) for a in ("-50.00", "-51.00"))
        rule = _rule(tagged, "Maine", "Vacation")
        assert _apply(tagged, rule, dry_run=False)["tagged"] == 2
        _ok(_put(tagged, off, "Vacation"))
        _ok(tagged.patch(f"/transactions/{off}", json={"category": "expenses.dining"}))
        assert _apply(tagged, rule, dry_run=True)["tagged"] == 0
        assert _apply(tagged, rule, dry_run=False)["tagged"] == 0
        assert (_of(tagged, kept), _of(tagged, off)) == (["Maine", "Vacation"], ["Vacation"])
        # Another rule gives it no more than this one does; the person can.
        assert _apply(tagged, _rule(tagged, "Maine"), dry_run=False)["tagged"] == 0
        _ok(_put(tagged, off, "Maine"))
        assert _of(tagged, off) == ["Maine"]

    def test_it_renames_and_tags_at_once(self, tagged: TestClient, migrated_engine: Engine) -> None:
        bank = _bank(tagged, migrated_engine)
        rule = _rule(tagged, "Maine", payee_name="Example Lodge")
        preview = _apply(tagged, rule, dry_run=True)
        applied = _apply(tagged, rule, dry_run=False)
        assert {k: v for k, v in preview.items() if k != "dry_run"} == {
            k: v for k, v in applied.items() if k != "dry_run"
        }
        assert applied["tagged"] == 1
        assert applied["payees_aliased"] == 1
        assert _of(tagged, bank) == ["Maine"]


class TestMergeAndDelete:
    def _id(self, client: TestClient, name: str) -> str:
        return next(str(t["id"]) for t in _ok(client.get("/tags")) if t["name"] == name)

    def test_they_reach_rules_and_a_rule_left_with_nothing_goes(self, tagged: TestClient) -> None:
        both = _rule(tagged, "Maine", payee_name="Example Lodge")
        alone, two = _rule(tagged, "Maine"), _rule(tagged, "Maine", "Vacation")
        _row(tagged, tags=["Maine"])
        listed = {t["name"]: t for t in _ok(tagged.get("/tags"))}
        assert [listed["Maine"][k] for k in ("count", "schedules", "rules")] == [1, 0, 3]
        gone = _ok(tagged.delete(f"/tags/{self._id(tagged, 'Maine')}"))
        assert gone == {"transactions": 1, "schedules": 0, "rules": 3}
        rules = _rules(tagged)
        assert {i: r["state"] for i, r in rules.items() if r["state"] != "archived"} == {
            both: "active",
            two: "active",
        }
        assert (rules[both]["payee_name"], rules[both]["tags"]) == ("Example Lodge", [])
        assert _names(rules[two]["tags"]) == ["Vacation"]
        assert alone not in {i for i, r in rules.items() if r["state"] == "active"}
        (audit,) = _audits("rule.archive")
        assert audit["after"]["reason"] == "tag_deleted"

    def test_a_merge_moves_a_rules_tag_once(self, tagged: TestClient) -> None:
        two, one = _rule(tagged, "Maine", "Vacation"), _rule(tagged, "Vacation")
        into = {"into": self._id(tagged, "Maine")}
        merged = _ok(tagged.post(f"/tags/{self._id(tagged, 'Vacation')}/merge", json=into))
        assert merged == {"transactions": 0, "schedules": 0, "rules": 2}
        rules = _rules(tagged)
        assert [_names(rules[r]["tags"]) for r in (two, one)] == [["Maine"], ["Maine"]]
        assert {rules[r]["state"] for r in (two, one)} == {"active"}
