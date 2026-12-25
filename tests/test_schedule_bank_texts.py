"""A schedule's list of bank texts, the preview of its three matching criteria
and the offer after a match by hand (issue #1622, DESIGN §6.1).

``contains`` takes a list of texts, any of which is enough, each a run of
whole words or, with ``anywhere``, also inside a word. ``POST
/schedules/match-preview`` holds an unsaved form against the account's recent
bank transactions. A match a person makes says whether the bank's text agreed
and what to add when it did not. Synthetic data only.
"""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text

from purser.match_criteria import offered_text
from tests.conftest import today
from tests.test_amount_option import OLD, PAYEE, _match_cards, _run, _schedule
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_schedule_payee_match import (
    CHECKING,
    SAVINGS,
    _first,
    _matches,
    _patch,
    seeded,  # noqa: F401 (fixture re-export)
)

pytestmark = pytest.mark.usefixtures("seeded")


def _texts(*given: str | tuple[str, bool]) -> list[dict[str, Any]]:
    return [
        {"text": t, "anywhere": False} if isinstance(t, str) else {"text": t[0], "anywhere": t[1]}
        for t in given
    ]


def _bank(client: TestClient, engine: Engine, schedule: dict[str, Any], payee: str) -> str:
    on = date.fromisoformat(schedule["instances"][0]["date"])
    return _imported(client, engine, CHECKING, OLD, on, payee=payee)


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


class TestTheList:
    def test_it_is_stored_as_sent_without_doubles(self, client: TestClient) -> None:
        schedule = _schedule(
            client,
            payee_match="contains",
            payee_match_texts=[
                {"text": " XSTRM "},
                {"text": "xstrm", "anywhere": True},
                *_texts("sm"),
            ],
        )
        assert schedule["payee_match_texts"] == _texts(("xstrm", True), "sm")
        assert schedule["payee_match_text"] == "xstrm"
        kept = _patch(client, schedule, amount="-16.99")
        assert kept["payee_match_texts"] == schedule["payee_match_texts"]
        replaced = _patch(client, schedule, payee_match_texts=_texts("other media"))
        assert replaced["payee_match_texts"] == _texts("other media")
        cleared = _patch(client, schedule, payee_match="automatic")
        assert (cleared["payee_match"], cleared["payee_match_texts"]) == ("automatic", [])

    @pytest.mark.parametrize(
        ("fields", "says"),
        [
            ({"payee_match": "contains", "payee_match_texts": []}, "needs payee_match_texts"),
            ({"payee_match": "contains", "payee_match_texts": _texts("--")}, "letters or digits"),
            (
                {"payee_match": "contains", "payee_match_texts": _texts(("a-b c", True))},
                "at least 4 letters or digits",
            ),
            ({"payee_match": "equals", "payee_match_texts": _texts("a", "b")}, "one bank text"),
            ({"payee_match": "equals", "payee_match_texts": _texts(("abcd", True))}, "contains"),
            (
                {
                    "payee_match": "contains",
                    "payee_match_texts": _texts(*(f"text {n}" for n in range(11))),
                },
                "at most 10 bank texts",
            ),
            ({"payee_match": "contains", "payee_match_texts": _texts("x" * 201)}, "200 characters"),
            ({"payee_match": "automatic", "payee_match_texts": _texts("xstrm")}, "only to"),
            (
                {
                    "payee_match": "contains",
                    "payee_match_texts": _texts("xstrm"),
                    "payee_match_text": "xstrm",
                },
                "not both",
            ),
        ],
    )
    def test_refusals_change_nothing(
        self, client: TestClient, fields: dict[str, Any], says: str
    ) -> None:
        schedule = _schedule(client)
        resp = client.patch(f"/schedules/{schedule['id']}", json=fields)
        assert resp.status_code == 422, resp.text
        assert says in resp.json()["detail"]
        body = {
            "account": CHECKING,
            "rrule": "FREQ=MONTHLY",
            "amount": OLD,
            "category": "expenses.streaming",
            "payee": "Another",
            **fields,
        }
        assert client.post("/schedules", json=body).status_code == 422
        (kept,) = client.get("/schedules").json()
        assert (kept["payee_match"], kept["payee_match_texts"]) == ("automatic", [])

    @pytest.mark.parametrize(
        ("bank", "taken"),
        [
            ("ACH XSTRM MEDIA 0042", True),
            ("AUTOPAY PLUSMEDIAGROUP", True),
            ("AUTOPAY XSTRMMEDIA", False),
            ("CORNER MARKET", False),
        ],
    )
    def test_the_matcher_takes_a_row_any_text_accepts(
        self, client: TestClient, migrated_engine: Engine, bank: str, taken: bool
    ) -> None:
        """A row at the scheduled amount and date without any of the texts is
        only suggested."""
        schedule = _schedule(
            client,
            payee_match="contains",
            payee_match_texts=_texts("xstrm media", ("smedia", True)),
        )
        row = _bank(client, migrated_engine, schedule, bank)
        _run(client)
        found = _matches(migrated_engine, _first(schedule))
        assert [(m["posted_id"], m["state"]) for m in found] == [
            (row, "confirmed" if taken else "proposed")
        ]

    def test_a_client_of_the_previous_release_keeps_the_list(self, client: TestClient) -> None:
        """It sends the first text back with every save (decision 312)."""
        schedule = _schedule(
            client, payee_match="contains", payee_match_texts=_texts(("xstrm", True), "sm media")
        )
        saved = _patch(
            client, schedule, payee_match="contains", payee_match_text="xstrm", amount="-16.99"
        )
        assert saved["payee_match_texts"] == schedule["payee_match_texts"]
        changed = _patch(client, schedule, payee_match="contains", payee_match_text="other")
        assert changed["payee_match_texts"] == _texts("other")


class TestAddingAText:
    def test_automatic_keeps_the_payee_first(self, client: TestClient) -> None:
        schedule = _schedule(client)
        added = _patch(client, schedule, add_payee_match_text="XSTRM MEDIA")
        assert added["payee_match"] == "contains"
        assert added["payee_match_texts"] == _texts(PAYEE, "XSTRM MEDIA")
        again = _patch(client, schedule, add_payee_match_text="xstrm media")
        assert again["payee_match_texts"] == added["payee_match_texts"]

    def test_equals_keeps_its_text_and_a_list_grows(self, client: TestClient) -> None:
        schedule = _schedule(client, payee_match="equals", payee_match_texts=_texts("XSTRM"))
        assert _patch(client, schedule, add_payee_match_text="SM MEDIA")[
            "payee_match_texts"
        ] == _texts("XSTRM", "SM MEDIA")
        grown = _patch(client, schedule, add_payee_match_text="PLUS")
        assert grown["payee_match"] == "contains"
        assert grown["payee_match_texts"] == _texts("XSTRM", "SM MEDIA", "PLUS")

    def test_a_transfer_without_a_payee_keeps_the_other_accounts_name(
        self, client: TestClient
    ) -> None:
        schedule = _schedule(
            client, category=None, counterparty_account=SAVINGS, payee=None, memo="Weekly saving"
        )
        added = _patch(client, schedule, add_payee_match_text="ONLINE BANKING")
        assert added["payee_match_texts"] == _texts("Savings", "ONLINE BANKING")

    def test_it_goes_alone_and_is_audited(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import db
        from purser.models import AuditLog

        schedule = _schedule(client)
        both = {"add_payee_match_text": "xstrm", "payee_match": "contains"}
        assert client.patch(f"/schedules/{schedule['id']}", json=both).status_code == 422
        empty = {"add_payee_match_text": "--"}
        assert client.patch(f"/schedules/{schedule['id']}", json=empty).status_code == 422
        _patch(client, schedule, add_payee_match_text="xstrm")
        with db.get_sessionmaker()() as session:
            entry = (
                session.query(AuditLog)
                .filter(AuditLog.action == "schedule.update")
                .order_by(AuditLog.seq.desc())
                .first()
            )
            assert entry is not None and entry.before_after is not None
            assert entry.before_after["before"]["payee_match_texts"] is None
            assert entry.before_after["after"]["payee_match_texts"] == _texts(PAYEE, "xstrm")


# --------------------------------------------------------------------------
# The offer
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bank", "offer"),
    [
        ("XSTRM MEDIA 2419 DENVER", "XSTRM MEDIA"),
        ("0042 XSTRM MEDIA", "XSTRM MEDIA"),
        ("8841 0042", None),
        (" -- 12", None),
        ("", None),
    ],
)
def test_the_text_offered(bank: str, offer: str | None) -> None:
    assert offered_text(bank) == offer


class TestTheOffer:
    def _by_hand(self, client: TestClient, schedule: dict[str, Any], row: str) -> dict[str, Any]:
        body = {"expected_id": _first(schedule), "posted_id": row}
        resp = client.post("/matching/match", json=body)
        assert resp.status_code == 200, resp.text
        return dict(resp.json())

    def test_a_match_by_hand_offers_the_text_and_accepting_it_works(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS 0042")
        answer = self._by_hand(client, schedule, row)
        assert answer["bank_text"] == {
            "schedule_id": schedule["id"],
            "accepted": False,
            "offer": "ZQX HOLDINGS",
        }
        _patch(client, schedule, add_payee_match_text=answer["bank_text"]["offer"])
        # The next payment, worded the same with another number, matches alone.
        second = date.fromisoformat(schedule["instances"][1]["date"])
        _imported(client, migrated_engine, CHECKING, OLD, second, payee="ZQX HOLDINGS 0077")
        assert _run(client)["auto_matched"] == 1

    def test_find_payment_offers_it_too(self, client: TestClient, migrated_engine: Engine) -> None:
        schedule = _schedule(client)
        row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS 0042")
        resp = client.post(f"/expected/{_first(schedule)}/link", json={"posted_id": row})
        assert resp.status_code == 200, resp.text
        assert resp.json()["bank_text"] == {
            "schedule_id": schedule["id"],
            "accepted": False,
            "offer": "ZQX HOLDINGS",
        }

    def test_no_offer_when_the_text_agreed(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        row = _bank(client, migrated_engine, schedule, f"ACH {PAYEE.upper()} 0042")
        answer = self._by_hand(client, schedule, row)
        assert answer["bank_text"]["accepted"] is True
        assert answer["bank_text"]["offer"] is None

    @pytest.mark.parametrize(("count", "offer"), [(1, None), (2, "ZQX HOLDINGS")])
    def test_no_offer_when_the_match_finishes_the_schedule(
        self, client: TestClient, migrated_engine: Engine, count: int, offer: str | None
    ) -> None:
        schedule = _schedule(client, rrule=f"FREQ=WEEKLY;COUNT={count}")
        row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS 0042")
        found = self._by_hand(client, schedule, row)["bank_text"]
        assert (found["accepted"], found["offer"]) == (False, offer)

    def test_no_offer_when_the_list_is_full(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(
            client,
            payee_match="contains",
            payee_match_texts=_texts(*(f"word {n}" for n in range(10))),
        )
        row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS")
        found = self._by_hand(client, schedule, row)["bank_text"]
        assert (found["accepted"], found["offer"]) == (False, None)

    def test_an_entry_no_schedule_made_has_none(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        entry = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "expenses.streaming",
                "amount": OLD,
                "date": today().isoformat(),
                "payee": PAYEE,
                "status": "expected",
            },
        )
        assert entry.status_code == 201, entry.text
        row = _imported(client, migrated_engine, CHECKING, OLD, today(), payee="ZQX HOLDINGS")
        body = {"expected_id": entry.json()["id"], "posted_id": row}
        resp = client.post("/matching/match", json=body)
        assert resp.status_code == 200, resp.text
        assert resp.json()["bank_text"] is None

    @pytest.mark.parametrize("through", ["card", "confirm"])
    def test_confirming_a_suggested_match_offers_it_too(
        self, client: TestClient, migrated_engine: Engine, through: str
    ) -> None:
        schedule = _schedule(client)
        _bank(client, migrated_engine, schedule, "XSTRM MEDIA 0042")
        assert _run(client)["proposed"] == 1
        (match,) = _matches(migrated_engine, _first(schedule))
        if through == "card":
            (card,) = _match_cards(client)
            resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
            answer = resp.json()["match"]
        else:
            resp = client.post(f"/matching/{match['id']}/confirm")
            answer = resp.json()
        assert resp.status_code == 200, resp.text
        assert (answer["bank_text"]["accepted"], answer["bank_text"]["offer"]) == (
            False,
            "XSTRM MEDIA",
        )

    def test_a_token_that_cannot_read_is_not_told(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS")
        made = client.post("/tokens", json={"name": "writer", "scopes": ["write"]})
        assert made.status_code == 201, made.text
        resp = client.post(
            "/matching/match",
            json={"expected_id": _first(schedule), "posted_id": row},
            headers={"Authorization": f"Bearer {made.json()['token']}"},
        )
        assert resp.status_code in (200, 204), resp.text
        assert "ZQX" not in resp.text


def test_an_agent_is_offered_the_text_and_adds_it(
    client: TestClient, migrated_engine: Engine, live_server: LiveServer
) -> None:
    made = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
    token = made.json()["token"]
    schedule = _schedule(client)
    row = _bank(client, migrated_engine, schedule, "ZQX HOLDINGS 0042")
    (matched,) = _mcp_call(
        live_server.url, token, [("match", {"expected_id": _first(schedule), "posted_id": row})]
    )
    assert matched["bank_text"] == {"schedule_id": schedule["id"], "offer": "ZQX HOLDINGS"}
    update = {"schedule_id": schedule["id"], "add_payee_match_text": "ZQX HOLDINGS"}
    bad = {"schedule_id": schedule["id"], "payee_match_texts": [{"words": "x"}]}
    updated, refused = _mcp_call(
        live_server.url, token, [("update_schedule", update), ("update_schedule", bad)]
    )
    assert (updated["payee_match"], updated["payee_match_texts"]) == ("contains", 2)
    assert "bank text 1" in refused["error"]


# --------------------------------------------------------------------------
# The preview
# --------------------------------------------------------------------------


def _preview(client: TestClient, **fields: Any) -> dict[str, Any]:
    body = {
        "account": CHECKING,
        "rrule": "FREQ=WEEKLY",
        "dtstart": today().isoformat(),
        "payee": "City Water",
        "amount": "-86.00",
        **fields,
    }
    resp = client.post("/schedules/match-preview", json=body)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _verdicts(preview: dict[str, Any]) -> list[tuple[str, bool, bool, bool]]:
    return [
        (
            row["description"] or row["payee"],
            row["bank_text_agrees"],
            row["amount_agrees"],
            row["date_agrees"],
        )
        for row in preview["rows"]
    ]


class TestThePreview:
    @pytest.fixture
    def bank(self, seeded: None, client: TestClient, migrated_engine: Engine) -> None:  # noqa: F811
        for days, words, amount in (
            (0, "CITY WATER UTIL PMT", "-86.00"),
            (1, "CORNER MARKET 0042", "-86.00"),
            (7, "CITY WATER UTIL PMT", "-91.75"),
            (14, "CTYWTRUTIL 8841", "-79.10"),
            (17, "CITY WATER FEE", "-240.00"),
        ):
            on = today() - timedelta(days=days)
            _imported(client, migrated_engine, CHECKING, amount, on, payee=words)

    @pytest.mark.usefixtures("bank")
    def test_each_criterion_is_told_apart(self, client: TestClient) -> None:
        found = _preview(client, match_days=2)
        assert _verdicts(found) == [
            ("CITY WATER UTIL PMT", True, True, True),
            ("CORNER MARKET 0042", False, True, True),
            ("CITY WATER UTIL PMT", True, False, True),
            ("CTYWTRUTIL 8841", False, False, True),
            ("CITY WATER FEE", True, False, False),
        ]
        assert [row["matches"] for row in found["rows"]] == [True, False, False, False, False]
        assert (found["matched"], found["scanned"]) == (1, 5)
        assert (found["expected_amount"], found["expected_basis"]) == ("-86.00", "fixed")
        assert Decimal(found["amount_low"]) == Decimal(found["amount_high"]) == Decimal("-86.00")

    @pytest.mark.usefixtures("bank")
    def test_the_texts_and_the_allowance(self, client: TestClient) -> None:
        found = _preview(
            client,
            payee_match="contains",
            payee_match_texts=_texts("city water", ("wtrutil", True)),
            amount_match="within",
            within_percent="25",
        )
        assert found["matched"] == 3
        assert (Decimal(found["amount_low"]), Decimal(found["amount_high"])) == (
            Decimal("-107.50"),
            Decimal("-64.50"),
        )

    @pytest.mark.usefixtures("bank")
    def test_a_form_still_being_filled_in(self, client: TestClient) -> None:
        blank = _preview(client, payee_match="contains", payee_match_texts=_texts(""))
        assert not any(row["bank_text_agrees"] for row in blank["rows"])
        no_payee = _preview(client, payee=None)
        assert not any(row["bank_text_agrees"] for row in no_payee["rows"])
        no_amount = _preview(client, amount=None)
        assert all(row["amount_agrees"] for row in no_amount["rows"])
        assert (no_amount["expected_amount"], no_amount["amount_low"]) == (None, None)
        untyped = _preview(client, amount_match="within")
        assert untyped["amount_low"] == untyped["amount_high"]
        memo_only = _preview(client, payee=None, memo="City Water")
        assert memo_only["matched"] == 1

    @pytest.mark.usefixtures("bank")
    def test_a_later_start_is_compared_on_the_same_pattern(self, client: TestClient) -> None:
        later = _preview(client, dtstart=(today() + timedelta(days=28)).isoformat())
        assert later == _preview(client)
        once = _preview(client, rrule=None, once=True, dtstart=today().isoformat(), match_days=1)
        assert [row["date_agrees"] for row in once["rows"]] == [True, True, False, False, False]

    def test_a_transfer_is_named_by_its_other_account(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        for words in ("SAVINGS XFER", "ONLINE PAYMENT", "CORNER MARKET"):
            _imported(client, migrated_engine, CHECKING, "-86.00", today(), payee=words)
            _imported(client, migrated_engine, CHECKING, "86.00", today(), payee=words)
        form = {"payee": None, "counterparty_account": SAVINGS}

        def agreeing(found: dict[str, Any]) -> set[str]:
            return {row["description"] for row in found["rows"] if row["matches"]}

        out = _preview(client, **form)
        assert out["transfer_text"] == {"account_name": "Savings", "transfer_words": False}
        assert agreeing(out) == {"SAVINGS XFER"}
        into = _preview(client, **form, amount="86.00")
        assert into["transfer_text"] == {"account_name": "Savings", "transfer_words": True}
        assert agreeing(into) == {"SAVINGS XFER", "ONLINE PAYMENT"}
        assert _preview(client, **{**form, "payee": "Corner"})["transfer_text"] is None

    def test_an_edit_is_compared_with_its_estimate_and_the_banks_own_text(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last")
        on = date.fromisoformat(schedule["instances"][0]["date"])
        row = _imported(client, migrated_engine, CHECKING, "-17.25", on, payee="ZQX HOLDINGS 0042")
        body = {"expected_id": _first(schedule), "posted_id": row}
        assert client.post("/matching/match", json=body).status_code == 200
        form = {
            "schedule_id": schedule["id"],
            "payee": PAYEE,
            "amount": OLD,
            "amount_type": "estimated",
            "estimate_basis": "last",
        }
        found = _preview(client, **form)
        assert (Decimal(found["expected_amount"]), found["expected_basis"]) == (
            Decimal("-17.25"),
            "last",
        )
        assert found["amount_low"] is None  # any amount, an estimate's default
        # The match gave the row the schedule's payee; the preview still
        # shows and judges what the bank wrote.
        (shown,) = found["rows"]
        assert "ZQX" in (shown["description"] or shown["payee"])
        assert shown["bank_text_agrees"] is False
        # A new form has no history: its fallback is the estimate.
        del form["schedule_id"]
        assert Decimal(_preview(client, **form)["expected_amount"]) == Decimal(OLD)

    def test_a_linked_transfer_is_judged_by_the_text_on_either_account(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        out = _imported(client, migrated_engine, CHECKING, "-200.00", today(), payee="PAYROLL SAVE")
        into = _imported(client, migrated_engine, SAVINGS, "200.00", today(), payee="Deposit")
        linked = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out, "incoming_id": into}
        )
        assert linked.status_code == 200, linked.text
        form = {
            "payee": None,
            "counterparty_account": SAVINGS,
            "amount": "-200.00",
            "payee_match": "contains",
        }
        found = _preview(client, **form, payee_match_texts=_texts("payroll"))
        assert (found["matched"], found["scanned"]) == (1, 1)
        assert Decimal(found["rows"][0]["amount"]) == Decimal("-200.00")
        assert _preview(client, **form, payee_match_texts=_texts("deposit"))["matched"] == 1
        assert _preview(client, **form, payee_match_texts=_texts("rent"))["matched"] == 0
        # With no text asked for, its two accounts are enough, as they are
        # for the matcher.
        assert _preview(client, **{**form, "payee_match": "automatic"})["matched"] == 1

    def test_it_is_bounded_and_keeps_the_matches(
        self, client: TestClient, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import match_criteria

        monkeypatch.setattr(match_criteria, "PREVIEW_ROWS", 3)
        monkeypatch.setattr(match_criteria, "PREVIEW_SCAN", 6)
        for days in range(8):
            _imported(
                client,
                migrated_engine,
                CHECKING,
                "-86.00",
                today() - timedelta(days=days),
                payee="CITY WATER" if days in (5, 7) else "CORNER MARKET",
            )
        found = _preview(client, match_days=5)
        assert (found["scanned"], found["matched"]) == (6, 1)
        assert [row["date"] for row in found["rows"]] == [
            (today() - timedelta(days=days)).isoformat() for days in (0, 1, 5)
        ]
        old = today() - timedelta(days=match_criteria.PREVIEW_DAYS + 1)
        _imported(client, migrated_engine, SAVINGS, "5.00", old, payee="Deposit")
        assert _preview(client, account=SAVINGS)["scanned"] == 0

    def test_it_stores_nothing_and_needs_only_read(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        made = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        writes: list[str] = []

        def note(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
            if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
                writes.append(statement)

        event.listen(Engine, "before_cursor_execute", note)
        try:
            resp = client.post(
                "/schedules/match-preview",
                json={"account": CHECKING, "rrule": "FREQ=WEEKLY", "payee": "New Payee"},
                headers={"Authorization": f"Bearer {made.json()['token']}"},
            )
        finally:
            event.remove(Engine, "before_cursor_execute", note)
        assert resp.status_code == 200, resp.text
        assert not [w for w in writes if "audit" not in w and "api_tokens" not in w], writes
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM schedules")).scalar_one() == 0

    @pytest.mark.parametrize(
        ("fields", "status"),
        [
            ({"rrule": "nonsense"}, 422),
            ({"rrule": None}, 422),
            ({"account": "expenses.streaming"}, 422),
            ({"schedule_id": str(uuid.uuid4())}, 404),
            ({"payee_match_text": "x"}, 422),
        ],
    )
    def test_refusals(self, client: TestClient, fields: dict[str, Any], status: int) -> None:
        body = {"account": CHECKING, "rrule": "FREQ=WEEKLY", "amount": "-1.00", **fields}
        assert client.post("/schedules/match-preview", json=body).status_code == status
