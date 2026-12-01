"""A Plaid sync end to end (#688 slice 1b): one bundle archived as one raw
fetch before any ledger touch, the accounts discovered and mapped through
the existing form, holdings imported through the existing path, the true-up
gated on Plaid's reported cash, and Plaid's errors reaching feed health,
``feed_status`` and Needs attention as a Problems-level bank connection.

No test reaches Plaid (``tests/plaid_fake.py``)."""

import copy
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from purser import appsettings, attention
from purser.feed import importer, inventory, plaid_link, service
from purser.feed.providers import plaid as plaid_provider
from purser.models import (
    Account,
    BrokerageTrueUp,
    Connection,
    Event,
    HoldingsSnapshot,
    Posting,
    RawFetch,
    Transaction,
)
from tests import plaid_fake as fake


def set_keys(session: Session) -> None:
    plaid_link.set_keys(
        session,
        client_id=fake.CLIENT_ID,
        secret=fake.SECRET,
        environment="sandbox",
        actor_token_id=None,
    )
    session.commit()
    appsettings.invalidate()


def new_link(session: Session, item_id: str | None = None) -> Connection:
    connection = plaid_link._create_connection(
        session,
        access_token=fake.ACCESS_TOKEN_MARK,
        item_id=item_id or f"item-{uuid.uuid4().hex[:12]}",
        institution_id=fake.INSTITUTION_ID,
        institution_name=fake.INSTITUTION,
        environment="sandbox",
        actor_token_id=None,
    )
    session.commit()
    return connection


@pytest.fixture
def plaid(clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> fake.FakePlaid:
    fake.clear_plaid(db_session)
    # Earlier tests' SimpleFIN connections survive reset_db too: the feed
    # status, the inventory and Needs attention here are this test's alone.
    db_session.execute(update(Connection).values(status="disabled"))
    db_session.commit()
    set_keys(db_session)
    return fake.FakePlaid().standard().install(monkeypatch)


def map_both(session: Session, connection: Connection) -> dict[str, Account]:
    mapped = {}
    for external_id, name in (("acct-ira", "IRA"), ("acct-401k", "Retirement plan")):
        mapped[external_id] = service.map_account(
            session,
            connection_id=connection.id,
            external_id=external_id,
            create={"name": f"{name} {uuid.uuid4().hex[:6]}", "type": "brokerage"},
            actor_token_id=None,
        )
    session.commit()
    return mapped


def holdings_of(session: Session, account: Account) -> dict[str, tuple[Any, Any]]:
    rows = session.execute(
        select(HoldingsSnapshot).where(HoldingsSnapshot.account_id == account.id)
    ).scalars()
    return {r.symbol: (r.quantity, r.market_value) for r in rows}


def postings_total(session: Session, account: Account) -> Decimal:
    total = session.scalar(
        select(func.coalesce(func.sum(Posting.amount), 0)).where(Posting.account_id == account.id)
    )
    return Decimal(total)


class TestSync:
    def test_one_bundle_then_discovery_mapping_holdings_and_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        result = service.sync_connection(
            db_session, connection_id=connection.id, actor_token_id=None
        )
        db_session.commit()
        raws = (
            db_session.execute(select(RawFetch).where(RawFetch.connection_id == connection.id))
            .scalars()
            .all()
        )
        assert len(raws) == 1 and raws[0].source == "plaid"
        assert result["unmapped_accounts"] == 2
        assert plaid.count("/item/get") == 1
        assert plaid.count("/investments/holdings/get") == 1
        assert connection.status == "active"

        discovered = {
            d["external_id"]: d for d in service.discover_accounts(db_session, connection.id)
        }
        assert set(discovered) == {"acct-ira", "acct-401k"}  # checking is a later slice
        proposal = discovered["acct-ira"]["proposal"]
        assert proposal["type"] == "brokerage" and proposal["type_basis"] == "provider"
        assert proposal["confident"] is True
        assert discovered["acct-401k"]["balance"] == "23631.9805"
        assert discovered["acct-ira"]["org"] == fake.INSTITUTION

        accounts = map_both(db_session, connection)
        ira, k401 = accounts["acct-ira"], accounts["acct-401k"]
        # The map re-import stored today's sets, currency positions left out.
        assert holdings_of(db_session, ira) == {"AAAX": (Decimal("3.000000"), Decimal("320.7500"))}
        assert set(holdings_of(db_session, k401)) == {"BBBX", "MMFX"}

        # The next sync trues up the IRA, whose balance less holdings is its
        # reported cash; the 401(k)'s are 1,493.6527 apart: nothing posted.
        result = service.sync_connection(
            db_session, connection_id=connection.id, actor_token_id=None
        )
        db_session.commit()
        assert [t["account_id"] for t in result["balance_true_ups"]] == [str(ira.id)]
        assert postings_total(db_session, ira) == Decimal("0.0100")
        assert postings_total(db_session, k401) == 0
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(BrokerageTrueUp)
                .where(BrokerageTrueUp.account_id == k401.id)
            )
            == 0
        )
        entry = next(
            c
            for c in inventory.feed_inventory(db_session, redact=False)
            if c["connection_id"] == connection.id
        )
        assert entry["provider"] == "plaid"
        by_account = {a["account"]: a for a in entry["logins"][0]["accounts"]}
        assert by_account[k401.path]["cash_difference"] == "-1493.6527"
        assert by_account[ira.path]["cash_difference"] is None
        status = inventory.feed_status(db_session)
        assert status["plaid_links"] >= 1
        flagged = [a for a in status["attention"] if a.get("account") == k401.path]
        assert flagged and flagged[0]["problems"] == ["cash_mismatch -1493.6527"]
        login = next(lg for lg in status["logins"] if lg["provider"] == "plaid")
        assert login["status"] == "ok" and "action" not in login

    def test_a_sync_imports_no_rows_and_a_second_adds_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        accounts = map_both(db_session, connection)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()

        def counts() -> tuple[int, int]:
            ids = [a.id for a in accounts.values()]
            snapshots = db_session.scalar(
                select(func.count())
                .select_from(HoldingsSnapshot)
                .where(HoldingsSnapshot.account_id.in_(ids))
            )
            rows = db_session.scalar(
                select(func.count(func.distinct(Transaction.id)))
                .join(Posting, Posting.transaction_id == Transaction.id)
                .where(Posting.account_id.in_(ids), Transaction.origin == "import")
            )
            return int(snapshots or 0), int(rows or 0)

        before = counts()
        assert before[1] == 0  # holdings only: no imported rows
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        latest = service.latest_sync_fetch(db_session, connection.id)
        assert latest is not None
        importer.import_fetch(db_session, latest)
        db_session.commit()
        assert counts() == before

    def test_a_plaid_fetch_never_reaches_the_simplefin_row_recipe(
        self, plaid: fake.FakePlaid, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        map_both(db_session, connection)
        real = plaid_provider.account_set

        def with_rows(bundle: dict[str, Any]) -> dict[str, Any]:
            out = real(bundle)
            for account in out["accounts"]:
                account["transactions"] = [
                    {"id": "t1", "amount": "1.00", "posted": 1764374400, "description": "x"}
                ]
            return out

        monkeypatch.setattr(plaid_provider, "account_set", with_rows)
        latest = service.latest_sync_fetch(db_session, connection.id)
        with pytest.raises(plaid_provider.PlaidRowsUnsupported):
            importer.import_fetch(db_session, latest)
        db_session.rollback()

    def test_refetch_and_backfill_are_refused(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import clock

        connection = new_link(db_session)
        with pytest.raises(service.FeedError, match="Plaid link"):
            service.refetch_connection(
                db_session,
                connection_id=connection.id,
                start=clock.ledger_today(),
                end=None,
                accounts=None,
                actor_token_id=None,
            )
        with pytest.raises(service.FeedError, match="Plaid link"):
            service.backfill_connection(
                db_session, connection_id=connection.id, actor_token_id=None
            )


class TestErrors:
    def test_login_required_is_a_problem_to_repair_until_it_recovers(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        holdings_calls = plaid.count("/investments/holdings/get")
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert plaid.count("/investments/holdings/get") == holdings_calls  # skipped
        assert connection.status == "warning"
        events = (
            db_session.execute(
                select(Event).where(Event.entity_id == connection.id).order_by(Event.at)
            )
            .scalars()
            .all()
        )
        auth = [e for e in events if e.type == "feed.auth_required"]
        assert len(auth) == 1
        assert auth[0].payload["institution"] == fake.INSTITUTION
        assert auth[0].payload["code"] == "con.auth"
        assert fake.ACCESS_TOKEN_MARK not in str(auth[0].payload)

        login = next(
            lg for lg in inventory.feed_status(db_session)["logins"] if lg["provider"] == "plaid"
        )
        assert login["status"] == "needs_login" and login["action"] == "repair"

        picture = attention.picture(db_session)
        group = next(g for g in picture["groups"] if g["key"] == "bank_connections")
        assert group["level"] == "problem" and group["count"] == 1
        item = group["items"][0]
        assert item["provider"] == "plaid" and item["action"] == "repair"
        assert item["institution"] == fake.INSTITUTION and item["actions"] == []
        assert "bank_connections" in item["url"]
        summary = attention.summary(db_session)
        row = next(t for t in summary["types"] if t["key"] == "bank_connections")
        assert row["count"] == 1 and row["counted"] == 1

        # A second sync in the same state is the same episode.
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        plaid.answer("/item/get", fake.item_body())
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        types = [
            e.type
            for e in db_session.execute(
                select(Event).where(Event.entity_id == connection.id).order_by(Event.at)
            ).scalars()
        ]
        assert types.count("feed.auth_required") == 1
        assert types.count("feed.recovered") == 1
        assert connection.status == "active"
        assert not any(
            g["key"] == "bank_connections" for g in attention.picture(db_session)["groups"]
        )

    def test_an_item_plaid_lost_asks_for_a_new_link(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        plaid.answer("/item/get", fake.error_body("ITEM_ERROR", "ITEM_NOT_FOUND"), status=400)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        login = next(
            lg for lg in inventory.feed_status(db_session)["logins"] if lg["provider"] == "plaid"
        )
        assert login["status"] == "error" and login["action"] == "link_again"

    @pytest.mark.parametrize(
        ("error_type", "code", "http", "status_after"),
        [
            ("RATE_LIMIT_EXCEEDED", "ITEM_GET_LIMIT", 429, "active"),
            ("INVALID_INPUT", "INVALID_API_KEYS", 400, "error"),
        ],
    )
    def test_refusals_archive_nothing(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        error_type: str,
        code: str,
        http: int,
        status_after: str,
    ) -> None:
        connection = new_link(db_session)
        plaid.answer("/item/get", fake.error_body(error_type, code), status=http)
        with pytest.raises(service.FeedError) as exc:
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert fake.ACCESS_TOKEN_MARK not in str(exc.value)
        assert connection.status == status_after
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(RawFetch)
                .where(RawFetch.connection_id == connection.id)
            )
            == 0
        )
        failed = db_session.execute(
            select(Event).where(Event.entity_id == connection.id, Event.type == "sync.failed")
        ).scalar_one()
        assert failed.payload["provider"] == "plaid"
        assert ("deferred" in failed.payload) is (error_type == "RATE_LIMIT_EXCEEDED")
        assert plaid.count("/investments/holdings/get") == 0

    def test_without_keys_a_sync_fails_plainly(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        for key in appsettings.PLAID_KEYS:
            appsettings.reset_value(db_session, key, actor_token_id=None)
        db_session.commit()
        appsettings.invalidate()
        with pytest.raises(service.FeedError, match="NO_PLAID_KEYS"):
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        assert plaid.calls == []


_value = st.decimals(
    min_value=Decimal("0.01"),
    max_value=Decimal("99999"),
    places=6,
    allow_nan=False,
    allow_infinity=False,
)


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(values=st.lists(st.tuples(_value, _value), min_size=1, max_size=4))
def test_property_reimporting_a_bundle_adds_nothing(
    plaid: fake.FakePlaid,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    values: list[tuple[Decimal, Decimal]],
) -> None:
    """Any holdings, archived once and imported any number of times (the
    sync, the map re-import, a replay of the same fetch), give one snapshot
    row per symbol with the reported figures at the columns' scales."""
    body = fake.holdings_body()
    body["accounts"] = body["accounts"][:1]
    body["securities"] = []
    body["holdings"] = []
    for n, (quantity, value) in enumerate(values):
        body["securities"].append(fake.security(f"sec-{n}", ticker_symbol=f"P{n}X"))
        holding = fake.holding("acct-ira", f"sec-{n}", "1", "1", "1")
        holding.update(quantity=quantity, institution_value=value)
        body["holdings"].append(holding)
    plaid.answer("/investments/holdings/get", body)
    connection = new_link(db_session)
    service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    account = service.map_account(
        db_session,
        connection_id=connection.id,
        external_id="acct-ira",
        create={"name": f"P {uuid.uuid4().hex[:8]}", "type": "brokerage"},
        actor_token_id=None,
    )
    db_session.commit()
    first = holdings_of(db_session, account)
    latest = service.latest_sync_fetch(db_session, connection.id)
    for _ in range(2):
        importer.import_fetch(db_session, latest)
    service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    assert holdings_of(db_session, account) == first
    assert len(first) == len(values)
    for n, (quantity, value) in enumerate(values):
        stored_quantity, stored_value = first[f"P{n}X"]
        assert Decimal(stored_quantity) == quantity  # six places: the column's scale
        assert Decimal(stored_value) == value.quantize(Decimal("0.0001"), ROUND_HALF_UP)


def test_unvested_units_are_left_out_and_shown(plaid: fake.FakePlaid, db_session: Session) -> None:
    """A holding with fewer vested units than it holds is stored at its vested
    figures (decision 107); the true-up skips the account and the feed status
    says why it reads below the broker's balance."""
    body = fake.holdings_body()
    body["holdings"][2].update(vested_quantity=Decimal("100"), vested_value=Decimal("10050"))
    plaid.answer("/investments/holdings/get", body)
    connection = new_link(db_session)
    service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    accounts = map_both(db_session, connection)
    service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    k401 = accounts["acct-401k"]
    assert holdings_of(db_session, k401)["BBBX"] == (Decimal("100.000000"), Decimal("10050.0000"))
    assert postings_total(db_session, k401) == 0
    entry = next(
        c
        for c in inventory.feed_inventory(db_session, redact=False)
        if c["connection_id"] == connection.id
    )
    row = next(a for a in entry["logins"][0]["accounts"] if a["account"] == k401.path)
    assert row["unvested"] is True and row["cash_difference"] is None
    flagged = [
        a for a in inventory.feed_status(db_session)["attention"] if a.get("account") == k401.path
    ]
    assert flagged and flagged[0]["problems"] == ["unvested_holdings"]


class TestHoldingsMissing:
    """A sync whose holdings did not come (review of #882): the link shows its
    issue, its accounts stay listed and age, nothing is posted, and a long
    outage reaches Needs attention."""

    def _linked_and_mapped(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> tuple[Connection, dict[str, Account]]:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        accounts = map_both(db_session, connection)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        return connection, accounts

    def _counts(self, db_session: Session, accounts: dict[str, Account]) -> tuple[Any, ...]:
        ids = [a.id for a in accounts.values()]
        return (
            tuple(postings_total(db_session, a) for a in accounts.values()),
            db_session.scalar(select(func.count()).select_from(Transaction)),
            db_session.scalar(
                select(func.count())
                .select_from(BrokerageTrueUp)
                .where(BrokerageTrueUp.account_id.in_(ids))
            ),
            db_session.scalar(
                select(func.count())
                .select_from(HoldingsSnapshot)
                .where(HoldingsSnapshot.account_id.in_(ids))
            ),
        )

    def _plaid_login(self, db_session: Session, connection: Connection) -> dict[str, Any]:
        entry = next(
            c
            for c in inventory.feed_inventory(db_session, redact=False)
            if c["connection_id"] == connection.id
        )
        return entry["logins"][0]

    def test_history_still_arriving_keeps_the_accounts_and_posts_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, accounts = self._linked_and_mapped(plaid, db_session)
        before = self._counts(db_session, accounts)
        plaid.answer(
            "/investments/holdings/get",
            fake.error_body("ITEM_ERROR", "PRODUCT_NOT_READY"),
            status=400,
        )
        plaid.answer(
            "/accounts/get",
            {"accounts": fake.holdings_body()["accounts"], "item": {}, "request_id": "r"},
        )
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert plaid.count("/accounts/get") == 1
        assert self._counts(db_session, accounts) == before
        login = self._plaid_login(db_session, connection)
        assert login["issue"]["code"] == "gen.not_ready"
        assert "History still arriving" in login["issue"]["message"]
        assert all(a["holdings_missing"] for a in login["accounts"])
        status = next(
            lg for lg in inventory.feed_status(db_session)["logins"] if lg["provider"] == "plaid"
        )
        assert status["status"] == "error" and status["accounts"] == 2
        assert "not_read" in status  # the Item's checking account is not read
        flagged = {
            a["account"]: a["problems"] for a in inventory.feed_status(db_session)["attention"]
        }
        assert all("not_updated" in flagged[a.path] for a in accounts.values())
        discovered = service.discover_accounts(db_session, connection.id)
        assert {d["external_id"] for d in discovered} == {"acct-ira", "acct-401k"}
        true_ups = service._latest_sync_after(db_session, connection.id)["balance_true_up"]
        assert {t["status"] for t in true_ups} == {"holdings_missing"}
        # Shortly after linking it is no bank-connection problem.
        assert not any(
            g["key"] == "bank_connections" for g in attention.picture(db_session)["groups"]
        )

    def test_a_login_error_lists_the_known_accounts_without_balances(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, accounts = self._linked_and_mapped(plaid, db_session)
        before = self._counts(db_session, accounts)
        plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert plaid.count("/accounts/get") == 0  # it fails the same way: not asked
        assert self._counts(db_session, accounts) == before
        discovered = {
            d["external_id"]: d for d in service.discover_accounts(db_session, connection.id)
        }
        assert set(discovered) == {"acct-ira", "acct-401k"}
        assert all(d["balance"] is None for d in discovered.values())
        login = self._plaid_login(db_session, connection)
        assert login["action"] == "repair" and len(login["accounts"]) == 2

    def test_a_long_outage_goes_stale_and_reaches_needs_attention(
        self, plaid: fake.FakePlaid, db_session: Session, pinned_clock: Any
    ) -> None:
        from datetime import timedelta

        connection, _accounts = self._linked_and_mapped(plaid, db_session)
        down = fake.error_body("INSTITUTION_ERROR", "INSTITUTION_DOWN")
        plaid.answer("/investments/holdings/get", down, status=400)
        plaid.answer("/accounts/get", down, status=400)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert not any(
            g["key"] == "bank_connections" for g in attention.picture(db_session)["groups"]
        )
        stale_days = appsettings.effective().feed_stale_days
        pinned_clock.advance(timedelta(days=stale_days + 2))
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        login = self._plaid_login(db_session, connection)
        assert all(a["stale"] for a in login["accounts"])
        group = next(
            g for g in attention.picture(db_session)["groups"] if g["key"] == "bank_connections"
        )
        item = group["items"][0]
        assert item["action"] == "wait" and item["code"] == "gen.unavailable"
        assert "message" not in item

    def test_archived_bodies_never_hold_a_secret(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import crypto

        connection = new_link(db_session)
        # The fake's error text echoes the access token, as Plaid's can echo
        # request fields; the item answer carries it.
        plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        raws = (
            db_session.execute(select(RawFetch).where(RawFetch.connection_id == connection.id))
            .scalars()
            .all()
        )
        texts = [crypto.decrypt(r.payload_enc) for r in raws]
        assert texts and all(fake.ACCESS_TOKEN_MARK not in t for t in texts)
        assert any(plaid_provider.REDACTED in t for t in texts)
        for value in (fake.CLIENT_ID, fake.SECRET):
            assert all(value not in t for t in texts)


# ---------------------------------------------------------------- edge cases
# From the review of PR #882: the cash rule and the error paths on shapes the
# spike did not show.


def _with(mutate: Any) -> dict[str, Any]:
    body = copy.deepcopy(fake.holdings_body())
    mutate(body)
    return body


def _ira_of(body: dict[str, Any]) -> dict[str, Any]:
    return next(a for a in body["accounts"] if a["account_id"] == "acct-ira")


def _linked_and_mapped(
    session: Session, plaid_fake: fake.FakePlaid, body: dict[str, Any]
) -> tuple[Connection, dict[str, Account]]:
    plaid_fake.answer("/investments/holdings/get", body)
    connection = new_link(session)
    service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
    session.commit()
    accounts = map_both(session, connection)
    service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
    session.commit()
    return connection, accounts


def _true_up_of(session: Session, connection: Connection, account: Account) -> dict[str, Any]:
    after = service._latest_sync_after(session, connection.id)
    return next(t for t in after["balance_true_up"] if t["account_id"] == str(account.id))


class TestCashEdges:
    def test_no_cash_position_and_balance_equal_to_holdings_is_in_step(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            b["holdings"] = [h for h in b["holdings"] if h["security_id"] != "sec-usd"]
            _ira_of(b)["balances"]["current"] = Decimal("320.75")

        connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        ira = accounts["acct-ira"]
        assert _true_up_of(db_session, connection, ira)["status"] == "in_step"
        assert postings_total(db_session, ira) == 0

    def test_negative_cash_posts_a_negative_adjustment(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            for h in b["holdings"]:
                if h["account_id"] == "acct-ira" and h["security_id"] == "sec-usd":
                    h["quantity"] = h["institution_value"] = Decimal("-100.25")
            _ira_of(b)["balances"]["current"] = Decimal("220.50")

        connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        ira = accounts["acct-ira"]
        assert _true_up_of(db_session, connection, ira)["status"] == "adjusted"
        assert postings_total(db_session, ira) == Decimal("-100.2500")

    def test_two_currency_positions_sum_into_the_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            b["holdings"].append(fake.holding("acct-ira", "sec-usd2", "5", "1", "5"))
            b["securities"].append(fake.security("sec-usd2", name="USD sweep", type="cash"))
            _ira_of(b)["balances"]["current"] = Decimal("325.76")

        connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        ira = accounts["acct-ira"]
        assert _true_up_of(db_session, connection, ira)["status"] == "adjusted"
        assert postings_total(db_session, ira) == Decimal("5.0100")
        assert set(holdings_of(db_session, ira)) == {"AAAX"}

    def test_a_holding_without_price_or_quantity_posts_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            h = fake.holding("acct-ira", "sec-null", "1", "1", "1")
            h.update(quantity=None, institution_price=None, institution_value=None)
            b["holdings"].append(h)
            b["securities"].append(fake.security("sec-null", name="Mystery", ticker_symbol="MYST"))

        connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        ira = accounts["acct-ira"]
        status = _true_up_of(db_session, connection, ira)["status"]
        assert status in {"unpriced_holdings", "holdings_mismatch"}
        assert postings_total(db_session, ira) == 0

    def test_a_currency_position_without_a_value_posts_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            for h in b["holdings"]:
                if h["account_id"] == "acct-ira" and h["security_id"] == "sec-usd":
                    h["institution_value"] = None

        _connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        assert postings_total(db_session, accounts["acct-ira"]) == 0

    def test_unvested_units_without_a_vested_value_post_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        def m(b: dict[str, Any]) -> None:
            for h in b["holdings"]:
                if h["account_id"] == "acct-ira" and h["security_id"] == "sec-aaax":
                    h["vested_quantity"] = Decimal("1")
                    h["vested_value"] = None

        connection, accounts = _linked_and_mapped(db_session, plaid, _with(m))
        ira = accounts["acct-ira"]
        status = _true_up_of(db_session, connection, ira)["status"]
        assert status in {"unvested_holdings", "unpriced_holdings"}
        assert holdings_of(db_session, ira)["AAAX"][0] == Decimal("1.000000")
        assert postings_total(db_session, ira) == 0

    @pytest.mark.parametrize(
        ("endpoint", "error_type", "code"),
        [
            ("/investments/holdings/get", "ITEM_ERROR", "PRODUCT_NOT_READY"),
            ("/investments/holdings/get", "INSTITUTION_ERROR", "INSTITUTION_DOWN"),
            ("/item/get", "ITEM_ERROR", "ITEM_LOGIN_REQUIRED"),
        ],
    )
    def test_an_error_after_mapping_posts_nothing_and_shows(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        endpoint: str,
        error_type: str,
        code: str,
    ) -> None:
        connection, accounts = _linked_and_mapped(db_session, plaid, fake.holdings_body())
        before = {k: postings_total(db_session, a) for k, a in accounts.items()}
        rows = db_session.scalar(select(func.count()).select_from(Transaction))
        if endpoint == "/item/get":
            plaid.answer("/item/get", fake.item_body(error_code=code))
        else:
            plaid.answer(endpoint, fake.error_body(error_type, code), status=400)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert {k: postings_total(db_session, a) for k, a in accounts.items()} == before
        assert db_session.scalar(select(func.count()).select_from(Transaction)) == rows
        status = inventory.feed_status(db_session)
        assert "error" in str(status) or "repair" in str(status)

    def test_a_mixed_item_lists_only_investments_and_counts_the_rest(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        discovered = {
            d["external_id"] for d in service.discover_accounts(db_session, connection.id)
        }
        assert "acct-checking" not in discovered
        entry = next(
            c
            for c in inventory.feed_inventory(db_session, redact=False)
            if c["connection_id"] == connection.id
        )
        names = [a["name"] for lg in entry["logins"] for a in lg["accounts"]]
        assert not any("Checking" in (n or "") for n in names)
        assert [lg["other_accounts"] for lg in entry["logins"]] == [1]

    def test_a_security_gone_the_same_day_records_no_true_up(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, accounts = _linked_and_mapped(db_session, plaid, fake.holdings_body())
        k401 = accounts["acct-401k"]
        plaid.answer(
            "/investments/holdings/get",
            _with(
                lambda b: b.update(
                    holdings=[h for h in b["holdings"] if h["security_id"] != "sec-mmf"]
                )
            ),
        )
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        count = db_session.scalar(
            select(func.count())
            .select_from(BrokerageTrueUp)
            .where(BrokerageTrueUp.account_id == k401.id)
        )
        assert count == 0


def _counts(session: Session, connection: Connection) -> tuple[int, int, int]:
    """Archived fetches, holdings rows and ``connection.sync`` audit rows."""
    from purser.models import AuditLog

    raws = session.scalar(
        select(func.count()).select_from(RawFetch).where(RawFetch.connection_id == connection.id)
    )
    holdings = session.scalar(select(func.count()).select_from(HoldingsSnapshot))
    syncs = session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "connection.sync", AuditLog.entity_id == connection.id)
    )
    return int(raws or 0), int(holdings or 0), int(syncs or 0)


def _holding_value(value: str) -> str:
    text = fake.dumps(fake.holdings_body())
    marker = '"institution_value": 320.75'
    assert marker in text
    return text.replace(marker, f'"institution_value": {value}', 1)


class TestMalformedAnswers:
    """An answer Purser cannot read fails the sync on its worded path (#961):
    status ``error``, one ``sync.failed`` with Purser's own text, nothing
    archived, imported or audited as a sync. Before, each raised outside the
    error path and the link read healthy."""

    @pytest.mark.parametrize(
        ("endpoint", "status", "body", "words"),
        [
            ("/item/get", 200, "<html><body>Bad gateway</body></html>", "INVALID_RESPONSE"),
            (
                "/item/get",
                200,
                {"item": {"item_id": "i", "error": {"error_code": ["ITEM_LOCKED"]}}},
                "INVALID_RESPONSE/ITEM_ERROR_CODE_NOT_A_STRING",
            ),
            (
                "/investments/holdings/get",
                400,
                {"error_type": "ITEM_ERROR", "error_code": ["PRODUCT_NOT_READY"]},
                "INVALID_RESPONSE",
            ),
            (
                "/investments/holdings/get",
                200,
                _holding_value("1e400"),
                "INVALID_RESPONSE/NUMBER_OUT_OF_RANGE",
            ),
            (
                "/investments/holdings/get",
                200,
                _holding_value("1" * 21),
                "INVALID_RESPONSE/NUMBER_OUT_OF_RANGE",
            ),
        ],
    )
    def test_fails_the_sync_and_writes_nothing(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        endpoint: str,
        status: int,
        body: Any,
        words: str,
    ) -> None:
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        map_both(db_session, connection)
        before = _counts(db_session, connection)
        plaid.answer(endpoint, body, status=status)
        with pytest.raises(service.FeedError) as exc:
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert str(exc.value).startswith("sync failed: Plaid ") and words in str(exc.value)
        assert connection.status == "error"
        assert _counts(db_session, connection) == before
        failed = db_session.execute(
            select(Event).where(Event.entity_id == connection.id, Event.type == "sync.failed")
        ).scalar_one()
        assert words in failed.payload["error"] and failed.payload["provider"] == "plaid"
        # Purser's words only: nothing of the answer itself.
        assert "html" not in failed.payload["error"] and "1e400" not in failed.payload["error"]

    def test_stored_keys_no_header_can_carry_fail_the_sync_before_any_call(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        # As a key saved before set_keys refused them would be.
        appsettings.set_values(
            db_session, {plaid_link.KEY_SECRET: "sécret-" + "1" * 12}, actor_token_id=None
        )
        db_session.commit()
        appsettings.invalidate()
        with pytest.raises(service.FeedError, match="KEYS_NOT_PRINTABLE_ASCII"):
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert connection.status == "error" and plaid.calls == []
        assert _counts(db_session, connection)[0] == 0
        assert db_session.execute(
            select(Event).where(Event.entity_id == connection.id, Event.type == "sync.failed")
        ).scalar_one()

    def test_keys_no_header_can_carry_are_refused_when_saved(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        for client_id, secret in ((fake.CLIENT_ID, "sécret"), ("id\x07", fake.SECRET)):
            with pytest.raises(plaid_link.PlaidLinkError, match="printable ASCII") as exc:
                plaid_link.set_keys(
                    db_session,
                    client_id=client_id,
                    secret=secret,
                    environment="sandbox",
                    actor_token_id=None,
                )
            assert secret not in str(exc.value) and client_id not in str(exc.value)


class TestDailyLimit:
    def test_a_plaid_link_is_refused_past_the_daily_limit_before_any_call(
        self, plaid: fake.FakePlaid, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same limit as a SimpleFIN connection, checked before the
        dispatch (#961): every sync appends an archived fetch, and Plaid
        rate-limits ``/item/get`` per Item. Lowered from 24 to keep it fast."""
        from purser.feed import simplefin

        monkeypatch.setattr(simplefin, "BRIDGE_MAX_FETCHES_PER_DAY", 3)
        connection = new_link(db_session)
        for _ in range(3):
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
            db_session.commit()
        calls = len(plaid.calls)
        with pytest.raises(service.FeedError, match=r"Plaid sync limit reached \(3 syncs/day"):
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        assert len(plaid.calls) == calls
        assert _counts(db_session, connection)[0] == 3
        assert connection.status == "active"


class TestMasksStayOut:
    """A Plaid account's mask (#961) is shown only by the admin discovery:
    never in a name, the inventory, ``feed_status``, the mapping plan's names
    and paths, the ledger accounts it creates, an event, an audit row or a
    log line."""

    def test_only_the_admin_discovery_names_the_mask(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import json
        import logging

        from purser.feed import proposals
        from purser.models import AuditLog

        caplog.set_level(logging.DEBUG)
        capsys.readouterr()
        plaid.answer("/investments/holdings/get", fake.awkward_holdings_body())
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()

        discovered = {
            d["external_id"]: d for d in service.discover_accounts(db_session, connection.id)
        }
        for account_id, name, mask in fake.AWKWARD_ACCOUNTS:
            assert discovered[account_id]["name"] == name
            assert discovered[account_id].get("mask") == (mask or None)
        assert discovered["acct-ira"]["mask"] == fake.IRA_MASK

        full = inventory.feed_inventory(db_session, redact=False)
        names = {a["name"] for login in full[0]["logins"] for a in login["accounts"]}
        assert names == {n for _, n, _ in fake.AWKWARD_ACCOUNTS} | {"Example IRA", "Example 401k"}
        assert fake.mask_leaks(json.dumps(full, default=str), ids=False) == []
        redacted = inventory.feed_inventory(db_session, redact=True)
        assert fake.mask_leaks(json.dumps(redacted, default=str)) == []
        assert fake.mask_leaks(json.dumps(inventory.feed_status(db_session), default=str)) == []

        plan = proposals.plan(db_session)
        assert fake.mask_leaks(json.dumps([p.as_dict() for p in plan])) == []
        by_bank = sorted((p.bank_name, p.name, p.path) for p in plan)
        assert ("Example IRA", "Example IRA", "assets.example_ira") in by_bank
        assert ("Canary Rollover", "Canary Rollover", "assets.canary_rollover") in by_bank
        # Two accounts with one name get two names and paths, neither from a mask.
        same = [(n, path) for bank, n, path in by_bank if bank == "Canary Brokerage"]
        assert len(same) == 2 and len({n for n, _ in same}) == len({p for _, p in same}) == 2

        proposals.apply(db_session, items=[{"ref": p.ref} for p in plan], actor_token_id=None)
        db_session.commit()
        ledger = db_session.execute(
            select(Account.name, Account.path).where(Account.connection_id == connection.id)
        ).all()
        assert len(ledger) == len(plan)
        assert fake.mask_leaks(json.dumps([list(r) for r in ledger], default=str)) == []
        # A second sync with the accounts mapped: its events and audit rows.
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()

        db_session.expire_all()
        columns = [c.key for c in AuditLog.__mapper__.column_attrs]
        stored = json.dumps(
            [
                {key: getattr(row, key) for key in columns}
                for row in db_session.execute(select(AuditLog)).scalars()
            ],
            default=str,
        )
        assert fake.mask_leaks(stored, ids=False) == []
        payloads = json.dumps(db_session.execute(select(Event.payload)).scalars().all())
        assert fake.mask_leaks(payloads) == []
        logged = "\n".join(r.getMessage() + repr(r.__dict__) for r in caplog.records)
        printed = capsys.readouterr()
        assert fake.mask_leaks(logged + printed.out + printed.err, ids=False) == []
