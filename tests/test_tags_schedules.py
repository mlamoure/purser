# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Tags on scheduled transactions (issue #1728): kept on the schedule and on
its split lines, added to every transaction it enters or is matched to, and
never put back once a person took one off.

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import db, schedules
from purser.models import Schedule, Transaction
from tests.conftest import today
from tests.test_matching import _imported
from tests.test_memos import (  # noqa: F401 (fixture re-export)
    CHECKING,
    DINING,
    GROCERIES,
    SAVINGS,
    _ok,
    _register,
    _row,
    seeded,
)
from tests.test_occurrence_certainty import evidence
from tests.test_tags import _change, _line, _line_tags, _names, _of, _put, tagged  # noqa: F401

POSTED = "EXAMPLE GYM"


def _schedule(client: TestClient, *tags: str, **extra: Any) -> str:
    body = {
        "account": CHECKING,
        "category": GROCERIES,
        "rrule": "FREQ=WEEKLY",
        "dtstart": today().isoformat(),
        "amount": "-60.00",
        "amount_type": "fixed",
        "payee": "Example Gym",
        "autopost_policy": "wait_for_match",
        "tags": list(tags),
        **extra,
    }
    return str(_ok(client.post("/schedules", json=body))["id"])


def _read(client: TestClient, sid: str) -> dict[str, Any]:
    return dict(_ok(client.get(f"/schedules/{sid}")))


def _upcoming(client: TestClient, sid: str) -> list[dict[str, Any]]:
    return [i for i in _read(client, sid)["instances"] if i["status"] == "expected"]


def _match(client: TestClient, expected: str, bank: str) -> str:
    body = {"expected_id": expected, "posted_id": bank}
    return str(_ok(client.post("/matching/match", json=body))["id"])


def _unmatch(client: TestClient, match: str) -> str:
    return str(_ok(client.post(f"/matching/{match}/unmatch"))["recreated_expected_id"])


def _bank(client: TestClient, engine: Engine, amount: str = "-60.00", **extra: Any) -> str:
    return _imported(client, engine, CHECKING, amount, today(), POSTED, **extra)


def _money(engine: Engine) -> dict[str, list[Any]]:
    """Every financial row as it stands."""
    with engine.connect() as conn:
        return {
            table: [
                tuple(row)
                for row in conn.execute(text(f"SELECT {columns} FROM {table} ORDER BY id"))
            ]
            for table, columns in (
                (
                    "transactions",
                    "id, stable_id, date, status, occurrence_date, schedule_pinned_at, "
                    "superseded_by, reverses_id, payee_id",
                ),
                ("postings", "id, transaction_id, account_id, amount"),
                ("matches", "id, expected_id, posted_id, state"),
            )
        }


class TestTheSchedule:
    def test_it_is_created_read_and_edited_with_tags(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "vacation", "Maine")
        detail = _read(tagged, sid)
        assert _names(detail["tags"]) == ["Maine", "Vacation"]
        assert set(detail["tags"][0]) == {"id", "name", "color"}
        (listed,) = [s for s in _ok(tagged.get("/schedules")) if s["id"] == sid]
        assert listed["tags"] == detail["tags"]
        # A field left out keeps them, a list replaces them, [] clears them.
        assert _names(_ok(tagged.patch(f"/schedules/{sid}", json={"name": "Gym"}))["tags"]) == [
            "Maine",
            "Vacation",
        ]
        edited = _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Work expense"]}))
        assert _names(edited["tags"]) == ["Work expense"]
        assert _ok(tagged.patch(f"/schedules/{sid}", json={"tags": []}))["tags"] == []

    def test_an_unknown_name_is_refused_and_writes_nothing(self, tagged: TestClient) -> None:
        body = {
            "account": CHECKING,
            "category": GROCERIES,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount": "-60.00",
            "payee": "Example Gym",
            "tags": ["Mane"],
        }
        refused = tagged.post("/schedules", json=body)
        assert refused.status_code == 422
        assert refused.json()["detail"] == "There is no tag named “Mane”. The nearest: “Maine”."
        assert _ok(tagged.get("/schedules")) == []
        sid = _schedule(tagged, "Maine")
        assert tagged.patch(f"/schedules/{sid}", json={"tags": ["Zzz"]}).status_code == 422
        assert _names(_read(tagged, sid)["tags"]) == ["Maine"]

    def test_its_lines_take_tags_of_their_own(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        lines = [_line(GROCERIES, "-40.00", tags=["Maine"]), _line(DINING, "-20.00")]
        sid = _schedule(tagged, "Vacation", category=None, lines=lines)
        assert [_names(x["tags"]) for x in _read(tagged, sid)["lines"]] == [["Maine"], []]
        # An app that knows no tags sends the lines back without them.
        sent = [_line(GROCERIES, "-45.00"), _line(DINING, "-15.00")]
        kept = _ok(tagged.patch(f"/schedules/{sid}", json={"lines": sent}))
        assert [_names(x["tags"]) for x in kept["lines"]] == [["Maine"], []]
        # The bank row is split by the schedule, its lines tagged as planned.
        bank = _bank(tagged, migrated_engine)
        row = _upcoming(tagged, sid)[0]["transaction_id"]
        _match(tagged, row, bank)
        assert _of(tagged, bank) == ["Vacation"]
        assert _line_tags(tagged, bank) == {GROCERIES: ["Maine"], DINING: []}
        labels = {
            c["label"]: c["detail"]
            for c in _ok(tagged.get(f"/transactions/{bank}/history"))["changes"]
        }
        assert labels["Tag added"] == "Maine on a split line, by the schedule “Example Gym”"
        assert labels["Tags carried over"] == "Vacation, from the schedule “Example Gym”"

    def test_entering_a_split_gives_its_lines_their_tags(self, tagged: TestClient) -> None:
        lines = [_line(GROCERIES, "-40.00", tags=["Maine"]), _line(DINING, "-20.00")]
        sid = _schedule(tagged, category=None, lines=lines)
        row = _upcoming(tagged, sid)[0]["transaction_id"]
        entered = _ok(tagged.post(f"/expected/{row}/enter"))["transaction_id"]
        assert _line_tags(tagged, entered) == {GROCERIES: ["Maine"], DINING: []}


class TestWhatItAdds:
    def test_upcoming_rows_show_them_and_history_names_the_schedule(
        self, tagged: TestClient
    ) -> None:
        sid = _schedule(tagged, "Maine")
        rows = _upcoming(tagged, sid)
        assert len(rows) > 2 and {tuple(_names(r["tags"])) for r in rows} == {("Maine",)}
        item = next(
            i
            for i in _register(tagged, status=["expected"])
            if i["id"] == rows[0]["transaction_id"]
        )
        assert _names(item["tags"]) == ["Maine"]
        change = _change(tagged, rows[0]["transaction_id"])
        assert (change["label"], change["detail"]) == (
            "Tag added",
            "Maine, by the schedule “Example Gym”",
        )

    def test_entering_adds_nothing_again(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "Maine", "Vacation")
        row = _upcoming(tagged, sid)[0]["transaction_id"]
        _ok(_put(tagged, row, "Vacation"))  # a person took Maine off this one
        entered = _ok(tagged.post(f"/expected/{row}/enter"))["transaction_id"]
        assert _of(tagged, entered) == ["Vacation"]
        _ok(tagged.post("/schedules/materialize"))
        assert _of(tagged, entered) == ["Vacation"]

    def test_a_match_adds_them_beside_the_bank_rows_own(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        sid = _schedule(tagged, "Maine")
        bank = _bank(tagged, migrated_engine)
        _ok(_put(tagged, bank, "Work expense"))
        match = _match(tagged, _upcoming(tagged, sid)[0]["transaction_id"], bank)
        assert _of(tagged, bank) == ["Maine", "Work expense"]
        reopened = _unmatch(tagged, match)
        assert _of(tagged, bank) == ["Work expense"]
        assert _of(tagged, reopened) == ["Maine"]

    def test_a_tag_taken_off_the_bank_row_stays_off_when_matched_again(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        sid = _schedule(tagged, "Maine", "Vacation")
        bank = _bank(tagged, migrated_engine)
        match = _match(tagged, _upcoming(tagged, sid)[0]["transaction_id"], bank)
        _ok(_put(tagged, bank, "Vacation"))
        reopened = _unmatch(tagged, match)
        # Off the bank transaction, not off the payment.
        assert (_of(tagged, bank), _of(tagged, reopened)) == ([], ["Maine", "Vacation"])
        _match(tagged, reopened, bank)
        assert _of(tagged, bank) == ["Vacation"]

    def test_the_posted_copy_of_a_matched_pending_row_keeps_the_choice(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        from purser.feed import reconcile

        sid = _schedule(tagged, "Maine", "Vacation")
        pending = _bank(tagged, migrated_engine, status="pending")
        match = _match(tagged, _upcoming(tagged, sid)[0]["transaction_id"], pending)
        _ok(_put(tagged, pending, "Vacation"))
        posted = _bank(tagged, migrated_engine)
        with db.get_sessionmaker().begin() as session:
            row = session.get(Transaction, uuid.UUID(pending))
            successor = session.get(Transaction, uuid.UUID(posted))
            assert row is not None and successor is not None
            reconcile.void_pending(session, row, successor=successor)
        assert _of(tagged, posted) == ["Vacation"]
        reopened = _unmatch(tagged, match)
        assert (_of(tagged, posted), _of(tagged, reopened)) == ([], ["Maine", "Vacation"])

    def test_the_rows_after_a_skipped_one_have_them(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "Maine")
        first = _upcoming(tagged, sid)[0]
        _ok(tagged.post(f"/expected/{first['transaction_id']}/skip"))
        _ok(tagged.post("/schedules/materialize"))
        rows = _upcoming(tagged, sid)
        assert first["occurrence_date"] not in {r["occurrence_date"] for r in rows}
        assert {tuple(_names(r["tags"])) for r in rows} == {("Maine",)}


class TestChangingItsTags:
    def test_upcoming_rows_follow_and_recorded_ones_do_not(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        sid = _schedule(tagged, "Maine")
        first, second, third, *_ = [r["transaction_id"] for r in _upcoming(tagged, sid)]
        bank = _bank(tagged, migrated_engine)
        _match(tagged, first, bank)
        entered = _ok(tagged.post(f"/expected/{second}/enter"))["transaction_id"]
        _ok(_put(tagged, third, "Maine", "Work expense"))
        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Vacation"]}))
        assert (_of(tagged, bank), _of(tagged, entered)) == (["Maine"], ["Maine"])
        # A tag a person put on an upcoming row stays beside the new ones.
        assert _of(tagged, third) == ["Vacation", "Work expense"]
        rest = [r for r in _upcoming(tagged, sid) if r["transaction_id"] != third]
        change = _change(tagged, rest[0]["transaction_id"])
        assert (change["label"], change["detail"]) == (
            "Tags changed",
            "Added Vacation; removed Maine, by the schedule “Example Gym”",
        )
        assert rest and {tuple(_names(r["tags"])) for r in rest} == {("Vacation",)}

    def test_an_unchanged_tag_taken_off_one_row_is_not_put_back(self, tagged: TestClient) -> None:
        sid = _schedule(tagged, "Maine")
        row = _upcoming(tagged, sid)[0]["transaction_id"]
        _ok(_put(tagged, row))
        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Maine", "Vacation"]}))
        assert _of(tagged, row) == ["Vacation"]
        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Vacation", "Maine"]}))
        _ok(tagged.post("/schedules/materialize"))
        assert _of(tagged, row) == ["Vacation"]

    def test_it_writes_no_financial_row(self, tagged: TestClient, migrated_engine: Engine) -> None:
        """Tags are metadata: no posting, pin, match, date, amount or forecast
        figure moves, and no row is written again."""
        sid = _schedule(tagged, "Maine", amount_type="estimated", estimate_basis="last")
        first, second, third, *_ = [r["transaction_id"] for r in _upcoming(tagged, sid)]
        _match(tagged, first, _bank(tagged, migrated_engine))
        _ok(tagged.patch(f"/transactions/{second}", json={"amount": "-71.00"}))
        _ok(tagged.post(f"/expected/{third}/enter"))
        params = {"account": CHECKING, "days": 90}
        money, forecast = _money(migrated_engine), _ok(tagged.get("/forecast", params=params))

        _ok(tagged.patch(f"/schedules/{sid}", json={"tags": ["Vacation"]}))
        _ok(_put(tagged, _upcoming(tagged, sid)[-1]["transaction_id"], "Work expense"))
        _ok(tagged.post("/schedules/materialize"))
        assert _money(migrated_engine) == money
        assert _ok(tagged.get("/forecast", params=params)) == forecast

    def test_recreated_rows_start_with_the_schedules(self, tagged: TestClient) -> None:
        """An edit that plans the rows again starts them afresh, as memos do."""
        sid = _schedule(tagged, "Maine")
        _ok(_put(tagged, _upcoming(tagged, sid)[1]["transaction_id"], "Work expense"))
        moved = {"dtstart": (today() + timedelta(days=1)).isoformat()}
        _ok(tagged.patch(f"/schedules/{sid}", json=moved))
        rows = _upcoming(tagged, sid)
        assert rows and {tuple(_names(r["tags"])) for r in rows} == {("Maine",)}

    def test_an_untouched_row_is_still_released(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        """A row that carries only its schedule's tags is no row a person
        labelled: ending the schedule takes it away."""
        sid = _schedule(tagged, "Maine")
        _ok(_put(tagged, _upcoming(tagged, sid)[1]["transaction_id"], "Maine", "Vacation"))
        _ok(tagged.patch(f"/schedules/{sid}", json={"amount": "-65.00"}))
        assert {tuple(_names(r["tags"])) for r in _upcoming(tagged, sid)} <= {
            ("Maine",),
            ("Maine", "Vacation"),
        }
        with migrated_engine.connect() as conn:
            doubled = conn.execute(
                text(
                    "SELECT count(*) FROM transactions WHERE status = 'expected' "
                    "AND superseded_by IS NULL GROUP BY schedule_id, occurrence_date "
                    "HAVING count(*) > 1"
                )
            ).all()
        assert doubled == []


class TestProjectedSlots:
    def test_a_slot_with_evidence_is_adopted_with_the_tags(self, tagged: TestClient) -> None:
        """A projected slot somebody wrote evidence on becomes a row later: it
        arrives tagged and keeps its evidence."""
        sid = _schedule(tagged, "Maine")
        slot = today() + timedelta(days=70)
        path = f"/schedules/{sid}/occurrences/{slot}/certainty"
        written = tagged.patch(path, json={"amount": evidence("estimated")})
        assert written.status_code == 200, written.text
        with db.get_sessionmaker().begin() as session:
            schedule = session.get(Schedule, uuid.UUID(sid))
            assert schedule is not None
            schedules.materialize_schedule(session, schedule, horizon_days=80)
        read = _ok(tagged.get(path))
        assert read["slot"]["projected"] is False
        assert read["amount"]["note"] == evidence("estimated")["note"]
        assert _of(tagged, read["slot"]["transaction_id"]) == ["Maine"]

    def test_two_materializations_at_once_tag_each_row_once(
        self, tagged: TestClient, migrated_engine: Engine
    ) -> None:
        sid = _schedule(tagged, "Maine", "Vacation")
        barrier = Barrier(2)

        def attempt(_: int) -> None:
            with db.get_sessionmaker().begin() as session:
                session.execute(text("SET LOCAL lock_timeout = '5s'"))
                schedule = session.get(Schedule, uuid.UUID(sid))
                assert schedule is not None
                barrier.wait(timeout=10)
                schedules.materialize_schedule(session, schedule, horizon_days=120)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(attempt, range(2)))
        assert len(_days(migrated_engine, sid)) == len(set(_days(migrated_engine, sid))) > 12
        with migrated_engine.connect() as conn:
            tagged_rows = conn.execute(
                text(
                    "SELECT count(*) FROM transactions t WHERE schedule_id = :s AND "
                    "(SELECT count(*) FROM transaction_tags x WHERE x.stable_id = t.stable_id) = 2"
                ),
                {"s": sid},
            ).scalar_one()
        assert tagged_rows == len(_days(migrated_engine, sid))


def _days(engine: Engine, sid: str) -> list[date]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT occurrence_date FROM transactions WHERE schedule_id = :s"), {"s": sid}
            ).scalars()
        )


def test_deleting_and_merging_a_tag_reaches_the_schedule(tagged: TestClient) -> None:
    lines = [_line(GROCERIES, "-40.00", tags=["Maine"]), _line(DINING, "-20.00")]
    plain, split = _schedule(tagged, "Maine"), _schedule(tagged, category=None, lines=lines)
    ids = {t["name"]: t for t in _ok(tagged.get("/tags"))}
    assert ids["Maine"]["schedules"] == 2
    merged = _ok(
        tagged.post(f"/tags/{ids['Maine']['id']}/merge", json={"into": ids["Vacation"]["id"]})
    )
    assert (merged["schedules"], merged["rules"]) == (2, 0)
    assert _names(_read(tagged, plain)["tags"]) == ["Vacation"]
    assert _names(_read(tagged, split)["lines"][0]["tags"]) == ["Vacation"]
    assert {tuple(_names(r["tags"])) for r in _upcoming(tagged, plain)} == {("Vacation",)}
    gone = _ok(tagged.delete(f"/tags/{ids['Vacation']['id']}"))
    assert gone["schedules"] == 2
    assert _read(tagged, plain)["tags"] == []
    assert _read(tagged, split)["lines"][0]["tags"] == []
    assert {tuple(r["tags"]) for r in _upcoming(tagged, plain)} == {()}
