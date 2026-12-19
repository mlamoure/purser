"""Feed cost basis (issue #1325, decision 339).

SimpleFIN's convention is that ``cost_basis`` is a holding's TOTAL basis and
``purchase_price`` its cost per share; some institutions put the per-share
cost in ``cost_basis``, and a purchase price need not be the average cost.
``importer.feed_holding`` (the one function the import and the balance
true-up read a fetch's holdings through, decision 130) stores:

1. no ``cost_basis``: ``shares x purchase_price`` when both are sent, unless
   the setting is ``ignore``;
2. a ``cost_basis`` within cent-rounding of ``shares x purchase_price`` (the
   price's and the total's own), as sent (it is the total);
3. else a ``cost_basis`` equal to ``purchase_price``, read as per share;
4. else what the feed sent, read by the account's ``feed_cost_basis``
   setting: ``total`` (default), ``per_share`` (x shares) or ``ignore``.

``purser admin rederive-feed-basis`` re-derives stored feed snapshots' basis
from the archived envelopes through the same function.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser.feed.importer import feed_holding

from .test_feed import FeedHarness
from .test_mcp import LiveServer, _mcp_call
from .test_mcp import live_server as live_server

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "simplefin" / "holdings_cost_basis.json").read_text()
)
PATH = "assets.brokerage"
MODES = ("total", "per_share", "ignore")


def _holding(symbol: str) -> dict[str, Any]:
    (holding,) = [h for h in FIXTURE["accounts"][0]["holdings"] if h["symbol"] == symbol]
    return holding


def _basis(holding: dict[str, Any], mode: str = "total") -> Decimal | None:
    return feed_holding(holding, cost_basis_is=mode).cost_basis


class TestFeedHolding:
    def test_a_total_that_is_shares_times_price_is_kept_under_every_setting(self) -> None:
        for mode in MODES:
            assert _basis(_holding("TOTL"), mode) == Decimal("200.00")

    def test_an_exact_total_beside_a_cent_rounded_price_is_kept(self) -> None:
        # 3 x 33.33 = 99.99: the price is the 100.00 total rounded to cents.
        holding = {"symbol": "X", "shares": "3", "purchase_price": "33.33", "cost_basis": "100.00"}
        for mode in MODES:
            assert _basis(holding, mode) == Decimal("100.00")

    def test_the_tolerance_covers_the_totals_own_rounding(self) -> None:
        # 0.1 x 10.123 = 1.0123; the 1.01 total is that figure to the cent.
        holding = {"symbol": "X", "shares": "0.1", "purchase_price": "10.123", "cost_basis": "1.01"}
        for mode in MODES:
            assert _basis(holding, mode) == Decimal("1.01")

    def test_a_last_buy_price_does_not_override_the_total(self) -> None:
        assert _basis(_holding("LAST")) == Decimal("320.00")
        assert _basis(_holding("LAST"), "per_share") == Decimal("3200.0000")
        assert _basis(_holding("LAST"), "ignore") is None

    def test_a_cost_basis_equal_to_the_purchase_price_is_per_share(self) -> None:
        # Stored as the 12.50 the feed sent before decision 339: a 98% gain.
        for mode in MODES:
            assert _basis(_holding("PSPP"), mode) == Decimal("500.0000")

    def test_a_purchase_price_without_a_cost_basis_gives_shares_times_price(self) -> None:
        for mode in ("total", "per_share"):
            assert _basis(_holding("PONL"), mode) == Decimal("100.0000")

    def test_ignore_uses_no_basis_figure_from_the_feed(self) -> None:
        holding = {"symbol": "X", "shares": "100", "purchase_price": "50.00"}
        assert _basis(holding, "ignore") is None
        assert _basis(_holding("PONL"), "ignore") is None

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [("total", Decimal("30.00")), ("per_share", Decimal("240.0000")), ("ignore", None)],
    )
    def test_a_bare_cost_basis_is_read_by_the_setting(
        self, mode: str, expected: Decimal | None
    ) -> None:
        assert _basis(_holding("PSNP"), mode) == expected

    def test_no_basis_stays_unknown(self) -> None:
        for mode in MODES:
            assert _basis(_holding("NOBS"), mode) is None

    def test_a_per_share_cost_basis_without_a_share_count_is_unknown(self) -> None:
        assert _basis({"symbol": "X", "cost_basis": "4.00", "purchase_price": "4.00"}) is None
        assert _basis({"symbol": "X", "cost_basis": "4.00"}, "per_share") is None

    def test_a_zero_purchase_price_is_no_price(self) -> None:
        holding = {"symbol": "X", "shares": "3", "cost_basis": "90.00", "purchase_price": "0"}
        assert _basis(holding) == Decimal("90.00")
        zero = {"symbol": "X", "shares": "10", "purchase_price": "0.00", "cost_basis": "0.00"}
        assert _basis(zero, "ignore") is None
        assert _basis({"symbol": "X", "shares": "10", "purchase_price": "0.00"}) is None

    def test_the_product_is_rounded_to_the_column_half_away_from_zero(self) -> None:
        holding = {"symbol": "X", "shares": "0.5", "purchase_price": "0.00015"}
        assert _basis(holding) == Decimal("0.0001")

    @settings(max_examples=200, deadline=None)
    @given(
        shares=st.decimals(min_value=Decimal("0.0001"), max_value=Decimal("100000"), places=4),
        price=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("10000"), places=4),
        mode=st.sampled_from(["total", "per_share"]),
    )
    def test_shares_and_price_alone_give_the_total(
        self, shares: Decimal, price: Decimal, mode: str
    ) -> None:
        holding = {"symbol": "X", "shares": str(shares), "purchase_price": str(price)}
        basis = _basis(holding, mode)
        assert basis is not None
        assert abs(basis - shares * price) <= Decimal("0.00005")
        assert basis == basis.quantize(Decimal("0.0001"))

    @settings(max_examples=200, deadline=None)
    @given(
        shares=st.decimals(min_value=Decimal("0.0001"), max_value=Decimal("100000"), places=4),
        cost=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("10000"), places=4),
        mode=st.sampled_from(MODES),
    )
    def test_a_total_with_its_cent_rounded_average_price_is_kept(
        self, shares: Decimal, cost: Decimal, mode: str
    ) -> None:
        total = shares * cost
        price = cost.quantize(Decimal("0.01"))
        assume(price != total)
        holding = {
            "symbol": "X",
            "shares": str(shares),
            "purchase_price": str(price),
            "cost_basis": str(total),
        }
        assert _basis(holding, mode) == total


def _rows(engine: Engine, account_id: str) -> dict[str, Decimal | None]:
    with engine.connect() as conn:
        return {
            symbol: basis
            for symbol, basis in conn.execute(
                text(
                    "SELECT symbol, cost_basis FROM holdings_snapshots"
                    " WHERE account_id = :a AND source = 'feed'"
                ),
                {"a": account_id},
            )
        }


def _brokerage(harness: FeedHarness, mode: str | None = None) -> tuple[str, str]:
    harness.use_payload(FIXTURE)
    connection_id = harness.connect()
    created = harness.client.post(
        "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": PATH}
    ).json()
    if mode is not None:
        resp = harness.client.patch(f"/accounts/{created['id']}", json={"feed_cost_basis": mode})
        assert resp.status_code == 200, resp.text
    resp = harness.client.post(
        f"/connections/{connection_id}/map",
        json={"external_id": "Demo Brokerage", "account_id": created["id"]},
    )
    assert resp.status_code == 200, resp.text
    harness.sync(connection_id)
    return connection_id, created["id"]


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


class TestImport:
    @pytest.mark.parametrize(
        ("mode", "bare"),
        [
            (None, (Decimal("30.0000"), Decimal("320.0000"), Decimal("100.0000"))),
            ("total", (Decimal("30.0000"), Decimal("320.0000"), Decimal("100.0000"))),
            ("per_share", (Decimal("240.0000"), Decimal("3200.0000"), Decimal("100.0000"))),
            ("ignore", (None, None, None)),
        ],
    )
    def test_each_holding_stores_its_total_or_null(
        self,
        harness: FeedHarness,
        migrated_engine: Engine,
        mode: str | None,
        bare: tuple[Decimal | None, Decimal | None, Decimal | None],
    ) -> None:
        _, account_id = _brokerage(harness, mode)
        assert _rows(migrated_engine, account_id) == {
            "TOTL": Decimal("200.0000"),
            "LAST": bare[1],
            "PSPP": Decimal("500.0000"),
            "PSNP": bare[0],
            "NOBS": None,
            "PONL": bare[2],
        }

    def test_an_unknown_basis_reads_as_unknown_never_all_gain(self, harness: FeedHarness) -> None:
        _, account_id = _brokerage(harness, "ignore")
        summary = harness.client.get(f"/accounts/{account_id}/holdings/summary").json()
        lines = {line["symbol"]: line for line in summary["lines"]}
        assert lines["PSNP"]["cost_basis"] is None
        assert lines["PSNP"]["unrealized_gain"] is None and lines["PSNP"]["gain_pct"] is None
        assert lines["NOBS"]["unrealized_gain"] is None
        # Totals count only the lines whose gain is known (decision 121).
        assert lines["LAST"]["unrealized_gain"] is None
        assert lines["PONL"]["unrealized_gain"] is None
        assert Decimal(summary["cost_basis"]) == Decimal("700")  # TOTL and PSPP
        assert Decimal(summary["unrealized_gain"]) == Decimal("150")


class TestSetting:
    def test_admin_sets_it_audited_and_reads_it_back(self, harness: FeedHarness) -> None:
        created = harness.client.post(
            "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": PATH}
        ).json()
        assert created["feed_cost_basis"] == "total"
        resp = harness.client.patch(
            f"/accounts/{created['id']}", json={"feed_cost_basis": "per_share"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["feed_cost_basis"] == "per_share"
        items = harness.client.get("/audit", params={"action": "account.update"}).json()["items"]
        (row,) = [i for i in items if i["entity_id"] == created["id"]]
        assert row["before_after"]["before"]["feed_cost_basis"] == "total"
        assert row["before_after"]["after"]["feed_cost_basis"] == "per_share"

    def test_a_write_token_cannot_set_it(self, harness: FeedHarness) -> None:
        created = harness.client.post(
            "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": PATH}
        ).json()
        token = harness.client.post(
            "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
        ).json()["token"]
        harness.client.cookies.clear()
        resp = harness.client.patch(
            f"/accounts/{created['id']}",
            json={"feed_cost_basis": "ignore"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_only_a_brokerage_account_takes_it(self, harness: FeedHarness) -> None:
        created = harness.client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        ).json()
        resp = harness.client.patch(
            f"/accounts/{created['id']}", json={"feed_cost_basis": "per_share"}
        )
        assert resp.status_code == 422
        assert "brokerage" in resp.json()["detail"]


def _rederive(account: str | None = None, *, execute: bool) -> dict[str, Any]:
    from purser.admin import feed_basis
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        result = feed_basis.rederive(session, account_ref=account, execute=execute)
        session.commit()
    return result


def _archive(engine: Engine) -> list[tuple[Any, ...]]:
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text(
                    "SELECT id, fetched_at, content_hash, payload_enc FROM raw_fetches ORDER BY id"
                )
            )
        ]


class TestRederive:
    def _stored_before_335(self, engine: Engine, account_id: str) -> None:
        """What the importer stored before decision 339: the feed's figure."""
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE holdings_snapshots SET cost_basis = CASE symbol"
                    " WHEN 'PSPP' THEN 12.50 WHEN 'PONL' THEN NULL ELSE cost_basis END"
                    " WHERE account_id = :a"
                ),
                {"a": account_id},
            )

    def test_dry_run_counts_then_repairs_once_and_never_touches_the_archive(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        _, account_id = _brokerage(harness)
        self._stored_before_335(migrated_engine, account_id)
        archive = _archive(migrated_engine)

        dry = _rederive(PATH, execute=False)
        assert (dry["rows"], dry["changed"], dry["unread"], dry["executed"]) == (6, 2, 0, False)
        assert _rows(migrated_engine, account_id)["PSPP"] == Decimal("12.5000")

        done = _rederive(PATH, execute=True)
        assert (done["rows"], done["changed"], done["executed"]) == (6, 2, True)
        assert _rows(migrated_engine, account_id)["PSPP"] == Decimal("500.0000")
        assert _rows(migrated_engine, account_id)["PONL"] == Decimal("100.0000")
        again = _rederive(PATH, execute=True)
        assert again["changed"] == 0
        assert _archive(migrated_engine) == archive

        items = harness.client.get(
            "/audit", params={"action": "account.rederive_feed_basis"}
        ).json()["items"]
        (row,) = items  # the no-op run records nothing
        assert row["entity_id"] == account_id
        assert row["before_after"]["after"] == {
            "feed_cost_basis": "total",
            "rows": 6,
            "changed": 2,
            "unread": 0,
        }

    def test_a_new_setting_reaches_history_through_the_repair(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        _, account_id = _brokerage(harness)
        assert _rows(migrated_engine, account_id)["PSNP"] == Decimal("30.0000")
        resp = harness.client.patch(f"/accounts/{account_id}", json={"feed_cost_basis": "ignore"})
        assert resp.status_code == 200, resp.text
        assert _rederive(execute=True)["changed"] == 3
        rows = _rows(migrated_engine, account_id)
        assert rows["PSNP"] is None and rows["LAST"] is None and rows["PONL"] is None

    def test_a_row_the_fetch_no_longer_names_is_left_and_counted(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        _, account_id = _brokerage(harness)
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE accounts SET external_id = 'Another Account' WHERE id = :a"),
                {"a": account_id},
            )
        result = _rederive(PATH, execute=True)
        assert (result["rows"], result["changed"], result["unread"]) == (6, 0, 6)

    def test_a_remapped_account_never_takes_another_accounts_holding(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        # The same fetch lists "Other Brokerage" with its own TOTL (99 shares,
        # basis 1.00); the account is now mapped onto it.
        _, account_id = _brokerage(harness)
        before = _rows(migrated_engine, account_id)
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE accounts SET external_id = 'Other Brokerage' WHERE id = :a"),
                {"a": account_id},
            )
        result = _rederive(PATH, execute=True)
        assert (result["rows"], result["changed"], result["unread"]) == (6, 0, 6)
        assert _rows(migrated_engine, account_id) == before

    def test_closed_accounts_are_left_out(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        _, account_id = _brokerage(harness)
        self._stored_before_335(migrated_engine, account_id)
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE accounts SET closed_at = now() WHERE id = :a"), {"a": account_id}
            )
        everything = _rederive(execute=True)
        assert (everything["rows"], everything["accounts"]) == (0, [])
        from purser.admin.feed_basis import RederiveRefused

        with pytest.raises(RederiveRefused, match="is closed"):
            _rederive(PATH, execute=False)

    def test_the_cli_reports_then_repairs(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        from typer.testing import CliRunner

        from purser.cli import app

        _, account_id = _brokerage(harness)
        self._stored_before_335(migrated_engine, account_id)
        runner = CliRunner()
        dry = runner.invoke(app, ["admin", "rederive-feed-basis", PATH])
        assert dry.exit_code == 0, dry.output
        assert "assets.brokerage: 6 feed rows, 2 to change" in dry.output
        assert "Dry run" in dry.output
        assert _rows(migrated_engine, account_id)["PSPP"] == Decimal("12.5000")
        done = runner.invoke(app, ["admin", "rederive-feed-basis", "--yes"])
        assert done.exit_code == 0, done.output
        assert "Changed 2 of 6 feed rows" in done.output
        assert _rows(migrated_engine, account_id)["PSPP"] == Decimal("500.0000")
        refused = runner.invoke(app, ["admin", "rederive-feed-basis", "assets.nowhere"])
        assert refused.exit_code == 1


class TestMcp:
    def test_update_account_sets_it_with_an_admin_token_only(
        self, admin_client: TestClient, live_server: LiveServer
    ) -> None:
        admin_client.post(
            "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": PATH}
        )
        tokens = {
            scopes[-1]: admin_client.post(
                "/tokens", json={"name": f"agent-{scopes[-1]}", "scopes": scopes}
            ).json()["token"]
            for scopes in (["read", "write"], ["read", "write", "admin"])
        }
        call = ("update_account", {"account": PATH, "feed_cost_basis": "per_share"})
        (refused,) = _mcp_call(live_server.url, tokens["write"], [call])
        assert "admin token" in refused["error"]
        (done,) = _mcp_call(live_server.url, tokens["admin"], [call])
        assert done["feed_cost_basis"] == "per_share"
