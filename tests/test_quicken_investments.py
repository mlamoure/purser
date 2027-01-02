"""Value history for investment accounts from a Quicken for Mac data file
(issue #811, decision 170): preview and commit over real Postgres, from a
synthetic file (``tests/quicken_investment_store.py``).

What the tests pin:
- the right share count on every day and the right market value at every
  month end, for an account with buys, a sell, a reinvested dividend, a split
  and shares transferred in;
- a security priced only in the file is valued from the file's closes, and a
  provider's close completes a listed one without replacing the file's close
  of the same date;
- a closed account counts in net worth while it existed and is closed, at
  zero, from the file's closing date;
- the same import again writes nothing;
- the reconciliation report equals an independent computation;
- a feed account takes only the days before the feed's first holdings, and
  only with its cutoff.

Fixtures are synthetic: made-up securities and prices, no float.
"""

import json
import tempfile
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select

from purser import crypto, db, ledger, lineage, networth, quicken_investments, transfers
from purser.core import holdings as holdings_core
from purser.core import ledger as core_ledger
from purser.core import quicken_mac_investments as quicken
from purser.feed import trueup
from purser.holdings import prices, projection
from purser.holdings import service as holdings_service
from purser.ledger import LedgerError
from purser.ledger.errors import closed_account
from purser.models import (
    Account,
    AuditLog,
    HoldingsSnapshot,
    Lot,
    LotDisposition,
    Position,
    PositionEvent,
    Posting,
    RawFetch,
    SecurityPrice,
    Transaction,
)
from tests import quicken_investment_store as store
from tests.conftest import today
from tests.test_transfers import Harness, two_account_payload
from tests.test_transfers import harness as harness

D = Decimal
PREVIEW = "/import/quicken/investments/preview"
IMPORT = "/import/quicken/investments"
FUND = "EXAMPLE FUND A"
PLAN_FUND = "EXAMPLE PLAN FUND"
MONEY = D("0.0001")


def _year() -> int:
    """The first year of the synthetic history: two years back, so every
    date in it is in the past whatever day the test runs."""
    return today().year - 2


def _month_ends(first: date, last: date) -> list[date]:
    out = []
    year, month = first.year, first.month
    while True:
        nxt = date(year + (month == 12), month % 12 + 1, 1)
        end = nxt - timedelta(days=1)
        if end > last:
            return out
        out.append(end)
        year, month = nxt.year, nxt.month


def _post(
    client: TestClient,
    url: str,
    path: Path,
    request: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    with path.open("rb") as handle:
        return client.post(
            url,
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps(request)} if request is not None else {},
            headers=headers or {},
        )


def _headers(client: TestClient, scopes: list[str]) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": f"t-{'-'.join(scopes)}", "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _brokerage(client: TestClient, name: str, path: str, *, manual: bool = True) -> str:
    resp = client.post("/accounts", json={"name": name, "type": "brokerage", "path": path})
    assert resp.status_code == 201, resp.text
    account_id: str = resp.json()["id"]
    if manual:
        resp = client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
    return account_id


def _value(client: TestClient, path: str, day: date) -> Decimal:
    """What net worth counts for the account at ``path`` on ``day``: its cash
    and its holdings."""
    resp = client.get("/networth", params={"as_of": day.isoformat()})
    assert resp.status_code == 200, resp.text
    for line in resp.json()["breakdown"]:
        if line["path"] == path:
            return D(line["value"])
    return D(0)


def _cash(path: str, day: date) -> Decimal:
    """The account's cash at the end of ``day``: its pending and posted
    postings dated on or before it."""
    with db.get_sessionmaker()() as session:
        total = session.execute(
            select(func.coalesce(func.sum(Posting.amount), 0))
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Account.path == path,
                Transaction.status.in_(["pending", "posted"]),
                Transaction.date <= day,
            )
        ).scalar_one()
    return D(total)


def _holdings(client: TestClient, path: str, day: date) -> Decimal:
    """What the account's holdings are worth on ``day``: its total less its
    cash (nothing once it is closed)."""
    return _value(client, path, day) - _cash(path, day)


def _counts() -> dict[str, int]:
    """Row counts of everything the import writes."""
    with db.get_sessionmaker()() as session:
        return {
            "positions": session.execute(select(func.count()).select_from(Position)).scalar_one(),
            "events": session.execute(select(func.count()).select_from(PositionEvent)).scalar_one(),
            "prices": session.execute(select(func.count()).select_from(SecurityPrice)).scalar_one(),
            "snapshots": session.execute(
                select(func.count()).select_from(HoldingsSnapshot)
            ).scalar_one(),
            "accounts": session.execute(select(func.count()).select_from(Account)).scalar_one(),
            "transactions": session.execute(
                select(func.count()).select_from(Transaction)
            ).scalar_one(),
            "postings": session.execute(select(func.count()).select_from(Posting)).scalar_one(),
            "position_audit": session.execute(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.action.in_(
                        ["position.record", "position.import", "position.create", "price.import"]
                    )
                )
            ).scalar_one(),
        }


def _everything() -> dict[str, int]:
    """``_counts`` and the rest a re-run must not add to: lots, their
    dispositions and the archive of uploaded files."""
    with db.get_sessionmaker()() as session:
        return {
            **_counts(),
            "lots": session.execute(select(func.count()).select_from(Lot)).scalar_one(),
            "lot_dispositions": session.execute(
                select(func.count()).select_from(LotDisposition)
            ).scalar_one(),
            "archived": session.execute(select(func.count()).select_from(RawFetch)).scalar_one(),
        }


REGISTER = "register"  # a transfer with the checking account: the register import's
OWN = "own"  # everything else: this import's


class History:
    """The synthetic file and what it means, computed here from the tables
    below, never by the code under test."""

    def __init__(self, tmp_path: Path) -> None:
        y = _year()
        self.year = y
        self.split_day = date(y, 6, 3)
        self.plan_closed_on = date(y + 1, 3, 31)
        # The share count at the end of each day it changed, by hand.
        self.fund_counts: list[tuple[date, Decimal]] = [
            (date(y, 1, 10), D("10")),
            (date(y, 2, 14), D("15.5")),
            (date(y, 3, 20), D("12.25")),
            (date(y, 4, 15), D("12.373456")),
            (self.split_day, D("24.746912")),  # 2 for 1
            (date(y, 7, 8), D("28.746912")),
            (date(y + 1, 2, 10), D("20")),
        ]
        self.plan_counts: list[tuple[date, Decimal]] = [
            (date(y, 1, 31), D("100")),
            (date(y, 7, 31), D("150")),
            (date(y + 1, 3, 15), D("0")),
        ]
        # Cash, by hand: (day, effect on the account, whose row it is).
        self.brokerage_cash: list[tuple[date, Decimal, str]] = [
            (date(y, 1, 5), D("2000.00"), REGISTER),  # a contribution from checking
            (date(y, 1, 10), D("-1000.00"), OWN),  # a buy
            (date(y, 2, 14), D("-605.00"), OWN),  # a buy
            (date(y, 3, 20), D("390.00"), OWN),  # a sell
            (date(y, 4, 15), D("12.35"), OWN),  # a dividend ...
            (date(y, 4, 15), D("-12.35"), OWN),  # ... reinvested
            (date(y, 9, 15), D("14.37"), OWN),  # a dividend paid in cash
            (date(y, 10, 1), D("-25.00"), OWN),  # a fee
            (date(y + 1, 2, 10), D("437.35"), OWN),  # a sell
            (date(y + 1, 3, 1), D("-800.00"), REGISTER),  # proceeds out to checking
        ]
        self.plan_cash: list[tuple[date, Decimal, str]] = [
            (date(y, 1, 30), D("1500.00"), REGISTER),
            (date(y, 1, 31), D("-1000.00"), OWN),
            (date(y, 7, 31), D("-500.00"), OWN),
            (date(y + 1, 3, 15), D("1800.00"), OWN),  # everything sold
            (date(y + 1, 3, 20), D("-1800.00"), REGISTER),  # and moved out
        ]
        self.checking_opening = (date(y, 1, 2), D("5000.00"))
        self.month_ends = _month_ends(date(y, 1, 1), today())
        # Closes: every month end, as traded (the split halves the price).
        self.fund_closes: dict[date, Decimal] = {}
        self.plan_closes: dict[date, Decimal] = {}
        for index, day in enumerate(self.month_ends):
            before_split = day < self.split_day
            self.fund_closes[day] = (D("100") if before_split else D("50")) + D(index) / 4
            if day <= self.plan_closed_on:
                self.plan_closes[day] = D("10") + D(index) / 8
        self.fund_closes[date(y, 1, 10)] = D("100")

        file = store.InvestmentStore(tmp_path / "data")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        plan = file.add_account(
            "Old Plan", "DEFERREDCOMPRETIREMENT401K", closed_on=self.plan_closed_on
        )
        checking = file.add_account("Everyday Checking", "CHECKING")
        fund = file.add_security(FUND, "EXA")
        plan_fund = file.add_security(PLAN_FUND)  # no ticker: priced only here
        fees = file.add_category("Fees", store.EXPENSE)
        file.add_cash(checking, *self._text(self.checking_opening))
        # In date order, as Quicken's own lots saw them.
        file.add_transfer(checking, brokerage, date(y, 1, 5), "2000.00")
        file.add_action(brokerage, fund, date(y, 1, 10), store.BUY, units="10", amount="-1000")
        file.add_transfer(checking, plan, date(y, 1, 30), "1500.00")
        file.add_action(plan, plan_fund, date(y, 1, 31), store.BUY, units="100", amount="-1000")
        file.add_action(brokerage, fund, date(y, 2, 14), store.BUY, units="5.5", amount="-605")
        file.add_action(brokerage, fund, date(y, 3, 20), store.SELL, units="-3.25", amount="390")
        file.add_action(
            brokerage,
            fund,
            date(y, 4, 15),
            store.REINVEST_DIVIDEND,
            units="0.123456",
            cost_basis="12.35",
        )
        file.add_action(brokerage, fund, self.split_day, 0, ratio=("2", "1"))
        file.add_action(brokerage, fund, date(y, 7, 8), store.ADD_SHARES, units="4")
        file.add_action(plan, plan_fund, date(y, 7, 31), store.BUY, units="50", amount="-500")
        # A cash dividend: its units are the shares it was paid on.
        file.add_action(
            brokerage, fund, date(y, 9, 15), store.DIVIDEND, units="28.746912", amount="14.37"
        )
        file.add_cash(brokerage, date(y, 10, 1), "-25.00", category=fees, payee="Example Broker")
        file.add_action(
            brokerage, fund, date(y + 1, 2, 10), store.SELL, units="-8.746912", amount="437.35"
        )
        file.add_transfer(brokerage, checking, date(y + 1, 3, 1), "800.00")
        file.add_action(
            plan, plan_fund, date(y + 1, 3, 15), store.SELL, units="-150", amount="1800"
        )
        file.add_transfer(plan, checking, date(y + 1, 3, 20), "1800.00")
        for day, close in self.fund_closes.items():
            file.add_quote(fund, day, str(close))
        for day, close in self.plan_closes.items():
            file.add_quote(plan_fund, day, str(close))
        self.path = file.close()

    @staticmethod
    def _text(row: tuple[date, Decimal]) -> tuple[date, str]:
        return row[0], str(row[1])

    @staticmethod
    def count_on(counts: list[tuple[date, Decimal]], day: date) -> Decimal:
        held = D(0)
        for when, quantity in counts:
            if when <= day:
                held = quantity
        return held

    @staticmethod
    def close_on(closes: dict[date, Decimal], day: date) -> Decimal | None:
        dated = [when for when in closes if when <= day]
        return closes[max(dated)] if dated else None

    def fund_value(self, day: date) -> Decimal:
        close = self.close_on(self.fund_closes, day)
        if close is None:
            return D(0)
        return (self.count_on(self.fund_counts, day) * close).quantize(MONEY)

    def plan_value(self, day: date) -> Decimal:
        close = self.close_on(self.plan_closes, day)
        if close is None:
            return D(0)
        return (self.count_on(self.plan_counts, day) * close).quantize(MONEY)

    @staticmethod
    def cash_on(rows: list[tuple[date, Decimal, str]], day: date, *whose: str) -> Decimal:
        """The cash by the end of ``day``: every row, or only ``whose``."""
        return sum((a for d, a, w in rows if d <= day and (not whose or w in whose)), D(0))

    def checking_cash(self, day: date) -> Decimal:
        total = self.checking_opening[1] if self.checking_opening[0] <= day else D(0)
        for rows in (self.brokerage_cash, self.plan_cash):
            total -= self.cash_on(rows, day, REGISTER)
        return total

    def request(self, *, again: bool = False) -> dict[str, Any]:
        """The first request creates the closed plan's account; a later one
        maps it, as the preview then shows it exists."""
        plan: Any = "assets.old_plan" if again else {"create": {"path": "assets.old_plan"}}
        return {
            "account_map": {"Brokerage One": "assets.brokerage_one", "Old Plan": plan},
            "security_map": {PLAN_FUND: "EXPLAN"},
            "close_closed": True,
        }

    def register_import(self, client: TestClient) -> dict[str, Any]:
        """The register import of the same file (issue #810): the checking
        account's rows and each transfer between checking and an investment
        account, both legs. It never brings the investment accounts' own
        rows."""
        request = {
            "account_map": {
                "Everyday Checking": "assets.checking",
                "Brokerage One": "assets.brokerage_one",
                "Old Plan": "assets.old_plan",
            }
        }
        resp = _post(client, "/import/quicken", self.path, request)
        assert resp.status_code == 200, resp.text
        result: dict[str, Any] = resp.json()
        return result


@pytest.fixture
def history(tmp_path: Path) -> History:
    return History(tmp_path)


def _checking(client: TestClient) -> None:
    resp = client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert resp.status_code == 201, resp.text


@pytest.fixture
def imported(admin_client: TestClient, history: History) -> dict[str, Any]:
    """The whole file, through both imports: this one, then the register
    import of the same file (the checking account and its transfers with the
    investment accounts), then this one again, which finds nothing new to
    record and can now close the liquidated plan. The first run's result,
    with the register import's under ``register`` and the last run's under
    ``second``."""
    _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
    _checking(admin_client)
    resp = _post(admin_client, IMPORT, history.path, history.request())
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    result["register"] = history.register_import(admin_client)
    resp = _post(admin_client, IMPORT, history.path, history.request(again=True))
    assert resp.status_code == 200, resp.text
    result["second"] = resp.json()
    return result


class TestHistory:
    def test_the_share_count_of_every_day(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        assert imported["positions_created"] == 2
        assert imported["splits_recorded"] == 1
        # One count per change day, less the split day and the day shares
        # were added: the split event, and the shares-added buy (#1344),
        # alone give that day's count.
        assert imported["quantities_recorded"] == (len(history.fund_counts) - 2) + len(
            history.plan_counts
        )
        assert imported["conflicts"] == []
        with db.get_sessionmaker()() as session:
            position = session.execute(
                select(Position).where(Position.symbol == "EXA")
            ).scalar_one()
            assert position.name == FUND
            rows = projection.position_events(session, [position.id])[position.id]
            timeline = holdings_core.Timeline(
                holdings_core.quantity_timeline([projection.event_fact(r) for r in rows])
            )
            day = date(history.year, 1, 1)
            while day <= today():
                assert timeline.quantity_on(day) == history.count_on(history.fund_counts, day), day
                day += timedelta(days=1)
            kinds = sorted(r.kind for r in rows)
            assert kinds.count("split") == 1 and kinds.count("set_quantity") == 5
            (added,) = [r for r in rows if r.kind == "buy"]
            assert (added.occurred_on, added.quantity, added.funded_from, added.price) == (
                date(history.year, 7, 8),
                D(4),
                "none",
                None,
            )
            stored = session.execute(
                select(PositionEvent).where(PositionEvent.position_id == position.id)
            ).scalars()
            assert {(r.origin, r.source_note) for r in stored} == {
                ("import", "Quicken for Mac data file")
            }
            split = next(r for r in rows if r.kind == "split")
            assert (split.occurred_on, split.split_numerator, split.split_denominator) == (
                history.split_day,
                2,
                1,
            )

    def test_the_market_value_at_every_month_end(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        assert len(history.month_ends) >= 23
        for day in history.month_ends:
            assert _holdings(admin_client, "assets.brokerage_one", day) == history.fund_value(
                day
            ), day
        assert _holdings(admin_client, "assets.brokerage_one", today()) == history.fund_value(
            today()
        )
        # The day before the history starts, nothing.
        assert _holdings(admin_client, "assets.brokerage_one", date(history.year, 1, 9)) == 0

    def test_value_is_continuous_across_the_split(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        """The file has no close between the split and the month's end: the
        close from before the split is in pre-split shares, and the recorded
        split halves it, so twice the shares are worth what they were."""
        before = _holdings(
            admin_client, "assets.brokerage_one", history.split_day - timedelta(days=1)
        )
        after = _holdings(
            admin_client, "assets.brokerage_one", history.split_day + timedelta(days=7)
        )
        assert before == after == history.fund_value(history.split_day - timedelta(days=1))

    def test_a_security_priced_only_in_the_file(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        """The plan's fund has no ticker: recorded under the symbol the
        request gives, valued from the file's closes alone."""
        year_end = date(history.year, 12, 31)
        assert history.plan_value(year_end) == D("150") * history.plan_closes[year_end]
        assert _holdings(admin_client, "assets.old_plan", year_end) == history.plan_value(year_end)
        with db.get_sessionmaker()() as session:
            sources = set(
                session.execute(
                    select(SecurityPrice.source).where(SecurityPrice.symbol == "EXPLAN")
                ).scalars()
            )
            assert sources == {"manual"}
            stored = session.execute(
                select(func.count())
                .select_from(SecurityPrice)
                .where(SecurityPrice.symbol == "EXPLAN")
            ).scalar_one()
        held = [
            d
            for d in history.plan_closes
            if date(history.year, 1, 31) <= d < date(history.year + 1, 3, 15)
        ]
        assert stored == len(held)

    def test_a_provider_completes_without_replacing_the_files_close(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        same_day = date(history.year, 10, 31)  # the file has a close here
        new_day = date(history.year, 11, 14)  # and none here
        with db.get_sessionmaker()() as session:
            account = session.execute(
                select(Account).where(Account.path == "assets.brokerage_one")
            ).scalar_one()
            projection.lock_account(session, account.id)
            prices._insert_closes(
                session, "EXA", "tiingo", [(same_day, D("999")), (new_day, D("60"))]
            )
            projection.project_account(session, account, from_date=same_day)
            session.commit()
        shares = history.count_on(history.fund_counts, new_day)
        assert _holdings(admin_client, "assets.brokerage_one", same_day) == history.fund_value(
            same_day
        )
        assert _holdings(admin_client, "assets.brokerage_one", new_day) == (
            shares * D("60")
        ).quantize(MONEY)
        # And the file's closes again change nothing: the provider's stay.
        again = _post(admin_client, IMPORT, history.path, history.request(again=True)).json()
        assert again["closes_recorded"] == again["closes_replaced"] == 0
        assert _holdings(admin_client, "assets.brokerage_one", new_day) == (
            shares * D("60")
        ).quantize(MONEY)

    def test_a_closed_liquidated_account_ends_at_zero_and_closes(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        """Created by the import; closed on the file's date once its cash is
        zero, which it is when the register import has brought the money
        moved in and out."""
        assert imported["accounts_created"] == ["assets.old_plan"]
        # Alone, this import leaves the plan's cash short by its transfers
        # with checking, so the first run leaves it open and says why.
        assert imported["closed"] == []
        (left,) = imported["left_open"]
        assert left["file_accounts"] == ["Old Plan"] and left["reason"] == "balance"
        assert left["balance"] == "300.00"  # 1,800 sold less 1,500 bought
        assert "300.00" in left["detail"]
        second = imported["second"]
        assert second["left_open"] == []
        assert second["closed"] == [
            {
                "file_accounts": ["Old Plan"],
                "account": "assets.old_plan",
                "closed_on": history.plan_closed_on.isoformat(),
            }
        ]
        accounts = {a["path"]: a for a in admin_client.get("/accounts?include_closed=true").json()}
        plan = accounts["assets.old_plan"]
        assert plan["type"] == "brokerage" and plan["holdings_source"] == "manual"
        assert plan["closed_at"][:10] == history.plan_closed_on.isoformat()
        # In net worth for the year it existed ...
        year_end = date(history.year, 12, 31)
        assert _holdings(admin_client, "assets.old_plan", year_end) == history.plan_value(year_end)
        assert history.plan_value(year_end) > 0
        resp = admin_client.get("/networth", params={"as_of": year_end.isoformat()}).json()
        assert D(resp["net_worth"]) == (
            history.plan_value(year_end)
            + history.fund_value(year_end)
            + history.cash_on(history.brokerage_cash, year_end)
            + history.cash_on(history.plan_cash, year_end)
            + history.checking_cash(year_end)
        )
        # ... zero cash and zero holdings on its closing date, and after.
        for day in (history.plan_closed_on, date(history.year + 1, 12, 31), today()):
            assert _cash("assets.old_plan", day) == 0
            assert _value(admin_client, "assets.old_plan", day) == 0

    def test_a_closed_account_is_refused_in_words_that_say_how_to_reopen(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#1714: a closed account that never held positions entered in Purser
        is refused; one that did reports each security it cannot change."""
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        plan_id = _brokerage(admin_client, "Old Plan", "assets.old_plan")
        said = closed_account("assets.old_plan")

        def plan() -> dict[str, Any]:
            resp = _post(admin_client, PREVIEW, history.path, history.request(again=True))
            assert resp.status_code == 200, resp.text
            (found,) = [
                a["plan"] for a in resp.json()["accounts"] if a["file_account"] == "Old Plan"
            ]
            return dict(found)

        assert admin_client.post(f"/accounts/{plan_id}/close", json={}).status_code == 200
        found = plan()
        assert found["refusal"] is None
        assert said in [c["detail"] for c in found["conflicts"]]

        with db.get_sessionmaker().begin() as session:
            session.get_one(Account, uuid.UUID(plan_id)).holdings_source = "feed"
        assert plan()["refusal"] == said

    def test_the_same_import_again_changes_nothing(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        before = _counts()
        # The very same request is refused whole: the account it would
        # create is there now.
        resp = _post(admin_client, IMPORT, history.path, history.request())
        assert resp.status_code == 422 and "assets.old_plan" in resp.json()["detail"]
        assert _counts() == before
        preview = _post(admin_client, PREVIEW, history.path, history.request(again=True)).json()
        for account in preview["accounts"]:
            plan = account["plan"]
            if plan is None:
                continue
            assert plan["quantities_to_record"] == plan["splits_to_record"] == 0
            assert plan["already_recorded"] > 0 and plan["refusal"] is None
        for security in preview["securities"]:
            assert security["closes"]["to_record"] == security["closes"]["to_replace"] == 0
        resp = _post(admin_client, IMPORT, history.path, history.request(again=True))
        assert resp.status_code == 200, resp.text
        again = resp.json()
        assert again["positions_created"] == again["quantities_recorded"] == 0
        assert again["splits_recorded"] == again["closes_recorded"] == again["closes_replaced"] == 0
        assert again["accounts_created"] == [] and again["closed"] == []
        assert again["closes_unchanged"] > 0
        assert again["cash_rows_recorded"] == 0
        for account in again["accounts"]:
            assert account["plan"]["cash"]["rows_to_record"] == 0
            assert account["plan"]["cash"]["already_recorded"] > 0
        assert _counts() == before

    def test_the_preview_says_what_the_commit_does(
        self, admin_client: TestClient, history: History
    ) -> None:
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        before = _counts()
        resp = _post(admin_client, PREVIEW, history.path, history.request())
        assert resp.status_code == 200, resp.text
        preview = resp.json()
        assert _counts() == before  # a preview writes nothing
        plans = {a["file_account"]: a["plan"] for a in preview["accounts"]}
        assert set(plans) == {"Brokerage One", "Old Plan"}
        assert plans["Old Plan"]["will_create"] == {
            "name": "Old Plan",
            "type": "brokerage",
            "path": "assets.old_plan",
        }
        closes = {s["security"]: s["closes"] for s in preview["securities"]}
        result = _post(admin_client, IMPORT, history.path, history.request()).json()
        assert result["quantities_recorded"] == sum(
            p["quantities_to_record"] for p in plans.values()
        )
        assert result["splits_recorded"] == sum(p["splits_to_record"] for p in plans.values())
        assert result["closes_recorded"] == sum(c["to_record"] for c in closes.values())
        assert result["cash_rows_recorded"] == sum(
            p["cash"]["rows_to_record"] for p in plans.values()
        )
        assert result["cash_rows_recorded"] == 8 + 3  # the tables in History, less transfers
        assert "No trade" in preview["not_imported"]
        assert preview["file"]["positions_checked"] == 2
        assert preview["file"]["positions_unverified"] == 0

    def test_the_reconciliation_report(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        """Every figure, against this test's own computation, before and
        after the register import's transfers are in."""
        days = [date(history.year, 12, 31), date(history.year + 1, 12, 31), today()]
        cent = D("0.01")
        for run, complete in ((imported, False), (imported["second"], True)):
            report = run["reconciliation"]
            by_account = {a["file_accounts"][0]: a for a in report["accounts"]}
            for name, value_of, rows in (
                ("Brokerage One", history.fund_value, history.brokerage_cash),
                ("Old Plan", history.plan_value, history.plan_cash),
            ):
                account = by_account[name]
                assert [r["as_of"] for r in account["balances"]] == [d.isoformat() for d in days]
                for row, day in zip(account["balances"], days, strict=True):
                    value = value_of(day).quantize(cent)
                    in_file = history.cash_on(rows, day)
                    register = history.cash_on(rows, day, REGISTER)
                    in_purser = in_file if complete else history.cash_on(rows, day, OWN)
                    assert D(row["file_value"]) == D(row["purser_value"]) == value
                    assert D(row["value_difference"]) == 0
                    assert D(row["file_cash"]) == in_file
                    assert D(row["file_register_transfers"]) == register
                    assert D(row["purser_cash"]) == in_purser
                    assert D(row["cash_difference"]) == in_purser - in_file
                    assert D(row["file_total"]) == value + in_file
                    assert D(row["purser_total"]) == value + in_purser
                    assert row["unpriced_in_file"] == 0
                    assert row["in_history"] is True and row["in_cash_history"] is True
                assert account["cash_reproduced"] is complete
            for row, day in zip(report["net_worth"], days, strict=True):
                holdings = history.fund_value(day) + history.plan_value(day)
                in_file = (
                    holdings
                    + history.cash_on(history.brokerage_cash, day)
                    + history.cash_on(history.plan_cash, day)
                    + history.checking_cash(day)
                ).quantize(cent)
                assert D(row["file_net_worth"]) == in_file
                if complete:
                    # Both imports in: Purser's net worth is the file's.
                    assert D(row["purser_net_worth"]) == in_file
                    assert D(row["difference"]) == 0

    def test_every_write_is_audited(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        with db.get_sessionmaker()() as session:
            actions = {
                action: count
                for action, count in session.execute(
                    select(AuditLog.action, func.count()).group_by(AuditLog.action)
                )
            }
        assert actions["quicken.investments_import"] == 2  # the two runs
        assert actions["position.create"] == 2
        assert actions["position.import"] == 2  # one per position, naming its events
        assert "position.record" not in actions
        assert actions["price.import"] == 2  # one per symbol
        assert actions["account.close"] == 1

    def test_month_end_closes_give_the_same_month_end_values(
        self, admin_client: TestClient, history: History
    ) -> None:
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        resp = _post(
            admin_client, IMPORT, history.path, {**history.request(), "price_dates": "month_end"}
        )
        assert resp.status_code == 200, resp.text
        for day in history.month_ends:
            assert _holdings(admin_client, "assets.brokerage_one", day) == history.fund_value(
                day
            ), day


class TestFeedAccounts:
    """The file owns the past, the feed owns the present."""

    def _fed(self, admin_client: TestClient, history: History) -> tuple[str, date]:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one", manual=False)
        first_feed = date(history.year + 1, 1, 15)
        with db.get_sessionmaker()() as session:
            for day, value in ((first_feed, "1234.00"), (first_feed + timedelta(days=30), "1300")):
                session.add(
                    HoldingsSnapshot(
                        account_id=uuid.UUID(account_id),
                        as_of=day,
                        symbol="EXA",
                        quantity=D("28.75"),
                        market_value=D(value),
                    )
                )
            session.commit()
        return account_id, first_feed

    def _request(self, cutoff: date | None) -> dict[str, Any]:
        request: dict[str, Any] = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        if cutoff is not None:
            request["account_options"] = {"Brokerage One": {"cutoff": cutoff.isoformat()}}
        return request

    def test_refused_without_the_cutoff(self, admin_client: TestClient, history: History) -> None:
        _account, first_feed = self._fed(admin_client, history)
        preview = _post(admin_client, PREVIEW, history.path, self._request(None)).json()
        plan = next(a["plan"] for a in preview["accounts"] if a["plan"] is not None)
        assert plan["holdings_source"] == "feed"
        assert plan["default_cutoff"] == first_feed.isoformat()
        assert first_feed.isoformat() in plan["refusal"]
        before = _counts()
        for cutoff in (None, first_feed + timedelta(days=1)):
            resp = _post(admin_client, IMPORT, history.path, self._request(cutoff))
            assert resp.status_code == 422, resp.text
            assert "cutoff" in resp.json()["detail"]
        assert _counts() == before

    def test_the_days_before_the_feed_are_the_files(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id, first_feed = self._fed(admin_client, history)
        resp = _post(admin_client, IMPORT, history.path, self._request(first_feed))
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert result["accounts_switched_to_manual"] == []
        # The history through the day before the feed's first holdings ...
        for day in history.month_ends:
            if day < first_feed:
                assert _holdings(admin_client, "assets.brokerage_one", day) == history.fund_value(
                    day
                )
        eve = first_feed - timedelta(days=1)
        assert _holdings(admin_client, "assets.brokerage_one", eve) == history.fund_value(eve)
        # ... and the feed's from then on, untouched.
        assert _holdings(admin_client, "assets.brokerage_one", first_feed) == D("1234")
        assert _holdings(admin_client, "assets.brokerage_one", today()) == D("1300")
        # Cash the same way: the file's own rows before the cutoff, and from
        # the cutoff on nothing of them. The feed keeps this account's balance
        # true, so one row on the cutoff takes the history's cash back out.
        own = history.cash_on(history.brokerage_cash, eve, OWN)
        assert own != 0 and _cash("assets.brokerage_one", eve) == own
        assert result["handovers_recorded"] == 1
        assert _cash("assets.brokerage_one", first_feed) == 0
        assert _value(admin_client, "assets.brokerage_one", today()) == D("1300")
        account = admin_client.get(f"/accounts/{account_id}").json()
        assert account["holdings_source"] == "feed"
        with db.get_sessionmaker()() as session:
            dated = session.execute(
                select(func.max(HoldingsSnapshot.as_of)).where(
                    HoldingsSnapshot.account_id == uuid.UUID(account_id),
                    HoldingsSnapshot.source == "manual",
                )
            ).scalar_one()
            assert dated < first_feed
            # Nothing the file says happened on or after the cutoff is recorded.
            latest = session.execute(select(func.max(PositionEvent.occurred_on))).scalar_one()
            assert latest < first_feed
        rows = {r["as_of"]: r for r in result["reconciliation"]["accounts"][0]["balances"]}
        assert rows[date(history.year, 12, 31).isoformat()]["in_history"] is True
        assert rows[today().isoformat()]["in_history"] is False
        # Again: nothing.
        before = _counts()
        again = _post(admin_client, IMPORT, history.path, self._request(first_feed)).json()
        assert again["quantities_recorded"] == again["closes_recorded"] == 0
        assert again["cash_rows_recorded"] == 0
        assert _counts() == before
        # The register import then brings the contribution from checking,
        # dated before the cutoff (a file import's row): the next run takes
        # that back out as well.
        _checking(admin_client)
        with db.get_sessionmaker()() as session:
            ledger.create_transfer(
                session,
                from_account_ref="assets.checking",
                to_account_ref="assets.brokerage_one",
                amount=D("2000.00"),
                date=date(history.year, 1, 5),
                requested_status=core_ledger.Status.POSTED,
                origin=core_ledger.Origin.IMPORT,
                token=None,
            )
            session.commit()
        plan = _post(admin_client, PREVIEW, history.path, self._request(first_feed)).json()
        assert plan["accounts"][0]["plan"]["cash"]["handover"] == "-2000.00"
        third = _post(admin_client, IMPORT, history.path, self._request(first_feed)).json()
        assert third["cash_rows_recorded"] == third["handovers_recorded"] == 1
        assert _cash("assets.brokerage_one", eve) == history.cash_on(history.brokerage_cash, eve)
        assert _cash("assets.brokerage_one", first_feed) == 0

    def test_an_import_and_a_close_of_its_symbol_do_not_deadlock(
        self, admin_client: TestClient, history: History
    ) -> None:
        """A close takes its symbol, then every account holding it, a feed
        account's history before the feed too (decision 340). An import takes
        its symbols before its accounts, so a second import of the file waits
        for a close of one of them instead of holding the account the close
        waits for."""
        account_id, first_feed = self._fed(admin_client, history)
        assert (
            _post(admin_client, IMPORT, history.path, self._request(first_feed)).status_code == 200
        )
        with db.get_sessionmaker()() as session:
            symbol = (
                session.execute(
                    select(Position.symbol).where(Position.account_id == uuid.UUID(account_id))
                )
                .scalars()
                .first()
            )
        assert symbol is not None
        statuses: list[int] = []
        pricer = db.get_sessionmaker()()
        try:
            projection.lock_symbol(pricer, symbol)  # the close has its symbol

            def again() -> None:
                resp = _post(admin_client, IMPORT, history.path, self._request(first_feed))
                statuses.append(resp.status_code)

            thread = threading.Thread(target=again)
            thread.start()
            thread.join(timeout=2)
            assert thread.is_alive()  # waiting for the symbol, holding no account
            prices.record_price(
                pricer,
                symbol=symbol,
                price_date=first_feed - timedelta(days=30),
                close=D("17"),
                token=None,
            )
            pricer.commit()
            thread.join(timeout=60)
        finally:
            pricer.close()
        assert statuses == [200]

    def test_a_new_position_and_an_import_of_its_symbol_do_not_deadlock(
        self, admin_client: TestClient, history: History
    ) -> None:
        """Symbol before account, everywhere (decision 340): an import holds
        the file's symbols and then locks the accounts it maps; a new
        position in one of those symbols on one of those accounts takes the
        symbol before the account, so it waits for the import holding
        nothing the import needs."""
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        source = quicken.read(history.path)
        importer = db.get_sessionmaker()()
        try:
            projection.lock_symbol(importer, "EXA")  # the import has its symbols

            def position() -> None:
                with db.get_sessionmaker()() as session:
                    holdings_service.record_position(
                        session,
                        account_ref=account_id,
                        symbol="EXA",
                        quantity=D("30"),
                        as_of=today(),
                        token=None,
                    )
                    session.commit()

            errors: list[BaseException] = []

            def run() -> None:
                try:
                    position()
                except BaseException as exc:
                    errors.append(exc)

            thread = threading.Thread(target=run)
            thread.start()
            thread.join(timeout=2)
            assert thread.is_alive()  # waiting for the symbol, holding no account
            result = quicken_investments.commit(
                importer, source, account_map={"Brokerage One": account_id}, token=None
            )
            assert result["conflicts"] == []
            importer.commit()
            thread.join(timeout=60)
        finally:
            importer.close()
        assert errors == []

    def test_the_history_is_what_a_switch_to_manual_regenerates(
        self, admin_client: TestClient, history: History
    ) -> None:
        """The rows the import leaves before the feed are the rows the
        projection derives: switching the account to hand-tracked holdings
        afterwards rewrites none of them."""
        account_id, first_feed = self._fed(admin_client, history)
        assert (
            _post(admin_client, IMPORT, history.path, self._request(first_feed)).status_code == 200
        )

        def rows() -> list[tuple[Any, ...]]:
            with db.get_sessionmaker()() as session:
                return sorted(
                    session.execute(
                        select(
                            HoldingsSnapshot.as_of,
                            HoldingsSnapshot.symbol,
                            HoldingsSnapshot.quantity,
                            HoldingsSnapshot.market_value,
                            HoldingsSnapshot.price,
                            HoldingsSnapshot.id,
                        ).where(
                            HoldingsSnapshot.account_id == uuid.UUID(account_id),
                            HoldingsSnapshot.source == "manual",
                            HoldingsSnapshot.as_of < first_feed,
                        )
                    )
                )

        before = rows()
        assert before
        resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        assert rows() == before

    def test_an_account_with_no_feed_is_switched_by_an_admin(
        self, admin_client: TestClient, history: History
    ) -> None:
        """Set to feed holdings (the default) but never fed: the import
        makes it hand-tracked, which is an admin's switch."""
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one", manual=False)
        request = self._request(None)
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        assert preview["requires_admin"] is True
        writer = _headers(admin_client, ["read", "write"])
        before = _counts()
        resp = _post(admin_client, IMPORT, history.path, request, headers=writer)
        assert resp.status_code == 403, resp.text
        assert "assets.brokerage_one" in resp.json()["detail"]
        assert _counts() == before
        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 200, resp.text
        assert resp.json()["accounts_switched_to_manual"] == ["assets.brokerage_one"]
        # Creating an account with holdings entered in Purser is an admin's too.
        create = {
            "account_map": {"Old Plan": {"create": {}}},
            "security_map": {PLAN_FUND: "EXPLAN"},
        }
        assert _post(admin_client, PREVIEW, history.path, create).json()["requires_admin"] is True
        resp = _post(admin_client, IMPORT, history.path, create, headers=writer)
        assert resp.status_code == 403 and "assets.old_plan" in resp.json()["detail"]
        resp = _post(admin_client, IMPORT, history.path, create)
        assert resp.status_code == 200 and resp.json()["accounts_created"] == ["assets.old_plan"]
        assert admin_client.get(f"/accounts/{account_id}").json()["holdings_source"] == "manual"
        assert _holdings(admin_client, "assets.brokerage_one", today()) == history.fund_value(
            today()
        )
        # Hand-tracked now: a writer's token can run it again.
        assert _post(admin_client, IMPORT, history.path, request, headers=writer).status_code == 200

    def test_a_signed_in_app_cannot_switch_an_account_to_hand_tracked(
        self, admin_client: TestClient, history: History
    ) -> None:
        """Decision 378: the switch is an administrator's, from the browser."""
        from tests.test_oauth_grants import _signed_in

        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one", manual=False)
        request = self._request(None)
        native = {"Authorization": f"Bearer {_signed_in(admin_client)['access_token']}"}
        before = _counts()
        preview = _post(admin_client, PREVIEW, history.path, request, headers=native)
        assert preview.status_code == 200 and preview.json()["requires_admin"] is True
        resp = _post(admin_client, IMPORT, history.path, request, headers=native)
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        assert detail["code"] == "browser_sign_in_required"
        assert detail["message"] == (
            "This device signed in to Purser for Linux without your account's permissions. "
            "Sign in again on this device and choose Allow. This import would create or switch "
            "these accounts with holdings entered in Purser: assets.brokerage_one."
        )
        assert _counts() == before
        assert _post(admin_client, IMPORT, history.path, request).status_code == 200


class TestRequests:
    def test_scopes(self, admin_client: TestClient, history: History) -> None:
        # An upload spends the server's disk: the preview needs write scope
        # too, though it changes nothing in the ledger.
        reader = _headers(admin_client, ["read"])
        writer = _headers(admin_client, ["read", "write"])
        assert _post(admin_client, PREVIEW, history.path, {}, headers=reader).status_code == 403
        assert _post(admin_client, IMPORT, history.path, {}, headers=reader).status_code == 403
        assert _post(admin_client, PREVIEW, history.path, {}, headers=writer).status_code == 200
        admin_client.cookies.clear()
        assert _post(admin_client, PREVIEW, history.path, {}).status_code == 401
        assert _post(admin_client, IMPORT, history.path, {}).status_code == 401

    def test_a_preview_before_any_mapping_lists_the_file(
        self, admin_client: TestClient, history: History
    ) -> None:
        resp = _post(admin_client, PREVIEW, history.path)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        accounts = {a["file_account"]: a for a in body["accounts"]}
        assert set(accounts) == {"Brokerage One", "Old Plan"}  # not the checking account
        assert accounts["Old Plan"]["closed"] is True
        assert accounts["Old Plan"]["closed_on"] == history.plan_closed_on.isoformat()
        assert accounts["Brokerage One"]["suggested_path"] == "assets.brokerage_one"
        assert accounts["Brokerage One"]["share_changes"] == 7
        assert all(a["plan"] is None for a in body["accounts"])
        securities = {s["security"]: s for s in body["securities"]}
        assert securities[FUND]["symbol"] == "EXA" and securities[FUND]["needs_symbol"] is False
        assert securities[PLAN_FUND]["symbol"] is None
        assert body["file"]["investment_accounts"] == 2 and body["file"]["split_rows"] == 1
        assert body["requires_admin"] is False

    def test_a_security_without_a_ticker_needs_a_symbol(
        self, admin_client: TestClient, history: History
    ) -> None:
        request = history.request()
        del request["security_map"]
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        securities = {s["security"]: s for s in preview["securities"]}
        assert securities[PLAN_FUND]["needs_symbol"] is True
        plans = {a["file_account"]: a["plan"] for a in preview["accounts"]}
        assert plans["Old Plan"]["needs_symbol"] == [PLAN_FUND]
        before = _counts()
        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 422 and PLAN_FUND in resp.json()["detail"]
        assert _counts() == before

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            (lambda r: r["account_map"].update({"No Such": "assets.brokerage_one"}), "No Such"),
            (lambda r: r["security_map"].update({"NO SUCH FUND": "ZZZ"}), "NO SUCH FUND"),
            (lambda r: r["security_map"].update({PLAN_FUND: "not a ticker!"}), "ticker"),
            (lambda r: r["account_map"].update({"Old Plan": "assets.checking"}), "brokerage"),
            (lambda r: r.update({"account_map": {}}), "nothing to import"),
        ],
    )
    def test_a_request_that_cannot_be_followed_is_refused_whole(
        self,
        admin_client: TestClient,
        history: History,
        change: Callable[[dict[str, Any]], None],
        message: str,
    ) -> None:
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        resp = admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        )
        assert resp.status_code == 201
        request = history.request()
        change(request)
        before = _counts()
        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 422, resp.text
        assert message in str(resp.json()["detail"])
        assert _counts() == before

    def test_a_file_that_is_not_a_quicken_file(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = tmp_path / "notes.txt"
        path.write_bytes(b"not a Quicken file")
        for url in (PREVIEW, IMPORT):
            resp = _post(admin_client, url, path, {"account_map": {"A": "assets.a"}})
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["code"] == "not_a_database"
            assert str(tmp_path) not in detail["message"] and "/tmp" not in detail["message"]
        resp = admin_client.post(PREVIEW, json={"account_map": {}})
        assert resp.status_code == 415


class TestUntrustedFile:
    """The investment half reads the same file as the register half, so it
    is held to the same rules (#878)."""

    def test_the_synthetic_history_reads_the_same_through_every_guard(
        self, history: History, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The guards refuse nothing the investment reader needs: the same
        dump with them as without them, and no call denied on the way."""
        from purser.core import quicken_mac

        denied: list[tuple[object, ...]] = []
        authorizer = quicken_mac._authorizer

        def recording(reads: Any, plain: Any) -> Callable[..., int]:
            check = authorizer(reads, plain)

            def wrapper(*args: Any) -> int:
                answer = check(*args)
                if answer != 0:  # SQLITE_OK
                    denied.append(args)
                return answer

            return wrapper

        monkeypatch.setattr(quicken_mac, "_authorizer", recording)
        guarded = quicken.read(history.path)
        assert denied == []
        assert guarded.positions and guarded.quotes

        def unguarded(connection: Any, reads: Any, budget: float) -> None:
            connection.execute("PRAGMA trusted_schema = OFF")
            connection.execute("PRAGMA query_only = ON")
            # Every table the reader names counts as checked: no guard at all.
            connection.plain_tables = {quicken_mac._fold(table) for table in reads}  # type: ignore[attr-defined]

        monkeypatch.setattr(quicken_mac, "_harden", unguarded)
        monkeypatch.setattr(quicken_mac, "_refuse_what_is_not_a_table", lambda *args: None)
        assert quicken.dump(guarded) == quicken.dump(quicken.read(history.path))

    def test_a_disguised_table_is_a_422_in_words_on_every_investment_route(
        self, admin_client: TestClient, history: History, tmp_path: Path
    ) -> None:
        """A virtual table where Quicken keeps its securities: refused on the
        investment routes and on the register import that carries the
        investment half, before anything is written."""
        crafted = tmp_path / "crafted" / "data"
        crafted.parent.mkdir()
        crafted.write_bytes(history.path.read_bytes())
        import sqlite3

        with sqlite3.connect(crafted) as db_file:
            try:
                db_file.executescript(
                    "ALTER TABLE ZSECURITY RENAME TO OLDSECURITY; CREATE VIRTUAL TABLE ZSECURITY "
                    "USING fts5(Z_PK, ZNAME, ZTICKER, ZDELETIONCOUNT); INSERT INTO ZSECURITY "
                    "SELECT Z_PK, ZNAME, ZTICKER, ZDELETIONCOUNT FROM OLDSECURITY;"
                )
            except sqlite3.OperationalError as exc:
                if "no such module" in str(exc):
                    pytest.skip(str(exc))
                raise
        db_file.close()
        _checking(admin_client)
        before = _counts()
        for url, request in (
            (PREVIEW, history.request()),
            (IMPORT, history.request()),
            ("/import/quicken/preview", {"investments": {}}),
        ):
            resp = _post(admin_client, url, crafted, request)
            assert resp.status_code == 422, (url, resp.text)
            detail = resp.json()["detail"]
            assert detail["code"] == "not_quicken", url
            assert detail["message"].startswith(
                "the uploaded file is not a Quicken for Mac data file Purser can read: "
                "ZSECURITY is a virtual table"
            ), url
        assert _counts() == before

    def test_a_number_the_ledger_cannot_hold_is_a_422_in_words(
        self, admin_client: TestClient, history: History, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A value, product or sum past the ledger's columns answers in words,
        not 500 (#878)."""
        from sqlalchemy.exc import DataError

        def preview_overflows(*args: Any, **kwargs: Any) -> Any:
            Decimal("1E+30").quantize(Decimal("0.01"))  # more digits than the context holds
            raise AssertionError("unreachable")

        def commit_overflows(*args: Any, **kwargs: Any) -> Any:
            from psycopg import errors as pg_errors

            raise DataError(
                "INSERT", {}, pg_errors.NumericValueOutOfRange("numeric field overflow")
            )

        monkeypatch.setattr(quicken_investments, "preview", preview_overflows)
        monkeypatch.setattr(quicken_investments, "commit", commit_overflows)
        for url in (PREVIEW, IMPORT):
            resp = _post(admin_client, url, history.path, history.request())
            assert resp.status_code == 422, (url, resp.text)
            assert "larger than Purser's ledger can hold" in resp.json()["detail"]

    def test_both_routes_need_read_scope_too(
        self, admin_client: TestClient, history: History
    ) -> None:
        """What Purser holds is a read: write alone may not see it."""
        write_only = _headers(admin_client, ["write"])
        for url in (PREVIEW, IMPORT):
            resp = _post(admin_client, url, history.path, history.request(), headers=write_only)
            assert resp.status_code == 403, url
            assert resp.json()["detail"] == "requires scope: read"


class TestTheUpload:
    """The upload handling is the register import's: its own size limit, a
    private directory, the file archived before anything is written."""

    def test_a_file_larger_than_a_json_request_is_accepted(
        self,
        clean_db: None,
        migrated_engine: Engine,
        history: History,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A data file is tens or hundreds of megabytes: both routes take it
        up to PURSER_QUICKEN_MAX_FILE_BYTES (1 GiB by default), not the
        general request limit."""
        from purser.api.app import create_app
        from purser.config import get_settings
        from tests.conftest import ADMIN_SETUP

        assert get_settings().quicken_max_file_bytes >= 100 * 1024 * 1024
        size = history.path.stat().st_size
        monkeypatch.setenv("PURSER_MAX_REQUEST_BYTES", "2048")
        monkeypatch.setenv("PURSER_QUICKEN_MAX_FILE_BYTES", str(size + 4096))
        get_settings.cache_clear()
        try:
            assert size > 2048
            with TestClient(create_app()) as client:
                assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
                assert _post(client, PREVIEW, history.path, {}).status_code == 200
                assert _post(client, IMPORT, history.path, {}).status_code == 422  # no mapping
            monkeypatch.setenv("PURSER_QUICKEN_MAX_FILE_BYTES", str(size // 2))
            get_settings.cache_clear()
            with TestClient(create_app()) as client:
                for url in (PREVIEW, IMPORT):
                    refused = _post(client, url, history.path, {})
                    assert refused.status_code == 413
                    assert f"{size // 2} bytes" in refused.json()["detail"]
        finally:
            monkeypatch.delenv("PURSER_MAX_REQUEST_BYTES")
            monkeypatch.delenv("PURSER_QUICKEN_MAX_FILE_BYTES")
            get_settings.cache_clear()

    def test_the_upload_is_deleted_and_the_file_archived_once(
        self,
        admin_client: TestClient,
        history: History,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser.api.quicken import uploads_dir
        from purser.models import RawFetch

        # An upload directory of this test's own (#888): the shared one under
        # the system temporary directory takes other tests' uploads, which
        # parallel workers send while this one looks.
        own = tmp_path / "tmp"
        own.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(own))
        assert uploads_dir().parent == own

        def archived() -> int:
            # raw_fetches is append-only and outlives a test: count, never list.
            with db.get_sessionmaker()() as session:
                return session.execute(
                    select(func.count()).select_from(RawFetch).where(RawFetch.source == "quicken")
                ).scalar_one()

        # A file no other test has: the archive knows a file by its content.
        file = store.InvestmentStore(history.path.parent / "unique")
        account = file.add_account("Brokerage One")
        fund = file.add_security(f"EXAMPLE FUND {uuid.uuid4().hex}", "EXA")
        file.add_action(account, fund, date(_year(), 2, 1), store.BUY, units="3", amount="-30")
        path = file.close()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        before = set(uploads_dir().iterdir())
        start = archived()
        assert _post(admin_client, PREVIEW, path, request).status_code == 200
        assert archived() == start  # a preview archives nothing
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert archived() == start + 1  # raw first
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert archived() == start + 1  # and the same file only once
        assert set(uploads_dir().iterdir()) == before  # nothing left behind

    def test_a_file_warning_reaches_the_preview(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        import sqlite3

        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        fund = file.add_security(FUND, "EXA")
        row = file.add_action(account, fund, date(_year(), 2, 1), store.BUY, units="3")
        path = file.close()
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE ZTRANSACTION SET ZENTEREDDATE = ZENTEREDDATE + 3600 WHERE Z_PK = ?", (row,)
            )
        preview = _post(admin_client, PREVIEW, path).json()
        (warning,) = preview["warnings"]
        assert warning["code"] == "off_noon_dates" and warning["count"] == 1
        assert "12:00 UTC" in warning["message"]


class TestWhatIsLeftOut:
    def test_a_position_whose_lots_disagree_is_left_out(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        good = file.add_security(FUND, "EXA")
        bad = file.add_security("EXAMPLE FUND B", "EXB")
        file.add_action(account, good, date(y, 2, 1), store.BUY, units="3")
        file.add_action(account, bad, date(y, 2, 1), store.BUY, units="5")
        file.break_lots(account, bad, "6")
        path = file.close()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        preview = _post(admin_client, PREVIEW, path, request).json()
        assert preview["file"]["positions_unverified"] == 1
        result = _post(admin_client, IMPORT, path, request).json()
        assert [(c["file_accounts"], c["security"], c["reason"]) for c in result["conflicts"]] == [
            (["Brokerage One"], "EXAMPLE FUND B", "unverified")
        ]
        assert result["positions_created"] == 1
        with db.get_sessionmaker()() as session:
            assert session.execute(select(Position.symbol)).scalars().all() == ["EXA"]

    def test_a_count_below_zero_is_recorded_as_zero(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        fund = file.add_security(FUND, "EXA")
        file.add_action(account, fund, date(y, 2, 1), store.BUY, units="3")
        file.add_action(account, fund, date(y, 3, 1), store.REMOVE_SHARES, units="-5")
        file.add_action(account, fund, date(y, 3, 9), store.ADD_SHARES, units="6")
        path = file.close()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        preview = _post(admin_client, PREVIEW, path, request).json()
        plan = preview["accounts"][0]["plan"]
        # The removal takes the 3 held; the count of 0 is then already given.
        assert plan["negative_days"] == 1 and plan["quantities_to_record"] == 2
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        with db.get_sessionmaker()() as session:
            counts = session.execute(
                select(
                    PositionEvent.occurred_on, PositionEvent.kind, PositionEvent.quantity
                ).order_by(PositionEvent.occurred_on, PositionEvent.created_at)
            ).all()
        assert counts == [
            (date(y, 2, 1), "set_quantity", D("3")),
            (date(y, 3, 1), "transfer_out", D("3")),
            (date(y, 3, 9), "buy", D("6")),
            (date(y, 3, 9), "set_quantity", D("4")),
        ]

    def test_two_records_of_one_security_are_one_position(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """A file can hold a security twice (re-added under the same
        ticker): both are recorded under the one symbol, their shares
        summed, a split folded into the count."""
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        first = file.add_security(FUND, "EXA")
        second = file.add_security("EXAMPLE FUND A (NEW)", "exa")
        file.add_action(account, first, date(y, 2, 1), store.BUY, units="3")
        file.add_action(account, second, date(y, 3, 1), store.BUY, units="2")
        file.add_action(account, first, date(y, 4, 1), 0, ratio=("3", "1"))
        file.add_quote(first, date(y, 2, 1), "10")
        file.add_quote(second, date(y, 2, 1), "11")  # they disagree: the longer history wins
        file.add_quote(first, date(y, 4, 1), "4")
        path = file.close()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        result = _post(admin_client, IMPORT, path, request)
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["positions_created"] == 1 and body["splits_recorded"] == 0
        assert body["accounts"][0]["plan"]["splits_folded"] == 1
        assert {s["close_disagreements"] for s in body["securities"]} == {1}
        assert _holdings(admin_client, "assets.brokerage_one", date(y, 2, 1)) == D("30")
        assert _holdings(admin_client, "assets.brokerage_one", date(y, 3, 1)) == D("50")
        assert _holdings(admin_client, "assets.brokerage_one", date(y, 4, 1)) == D("44")  # 9 + 2

    def test_history_recorded_by_hand_since_is_kept(
        self, admin_client: TestClient, history: History
    ) -> None:
        """A count a person recorded for a later day stands: the file's
        history is written before it and stops where the file does."""
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        later = today() - timedelta(days=3)
        resp = admin_client.post(
            f"/accounts/{account_id}/positions",
            json={"symbol": "EXA", "quantity": "42", "as_of": later.isoformat()},
        )
        assert resp.status_code == 201, resp.text
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        assert _post(admin_client, IMPORT, history.path, request).status_code == 200
        year_end = date(history.year, 12, 31)
        assert _holdings(admin_client, "assets.brokerage_one", year_end) == history.fund_value(
            year_end
        )
        close = history.close_on(history.fund_closes, today())
        assert close is not None
        assert _holdings(admin_client, "assets.brokerage_one", today()) == (
            D("42") * close
        ).quantize(MONEY)


class TestSharesWithoutCash:
    """Shares Added and Shares Removed (#1344, decision 343): each is its own
    event before the day's count, so performance counts it as money added
    or taken out."""

    def _file(self, tmp_path: Path) -> tuple[Path, int]:
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        fund = file.add_security(FUND, "EXA")
        file.add_action(account, fund, date(y, 2, 1), store.BUY, units="10", amount="-100")
        # Shares in, and a buy from cash, on one day.
        file.add_action(account, fund, date(y, 3, 1), store.ADD_SHARES, units="4")
        file.add_action(account, fund, date(y, 3, 1), store.BUY, units="2", amount="-20")
        file.add_action(account, fund, date(y, 4, 1), store.REMOVE_SHARES, units="-3")
        # Shares in and a sale of as many: the count does not move.
        file.add_action(account, fund, date(y, 5, 1), store.ADD_SHARES, units="1.5")
        file.add_action(account, fund, date(y, 5, 1), store.SELL, units="-1.5", amount="15")
        for month in range(1, 7):
            file.add_quote(fund, date(y, month, 1), "10")
        return file.close(), y

    @staticmethod
    def _events() -> list[tuple[date, str, Decimal, str | None, str]]:
        with db.get_sessionmaker()() as session:
            rows = session.execute(
                select(
                    PositionEvent.occurred_on,
                    PositionEvent.kind,
                    PositionEvent.quantity,
                    PositionEvent.funded_from,
                    PositionEvent.origin,
                ).order_by(PositionEvent.occurred_on, PositionEvent.created_at)
            ).all()
        return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def test_each_is_an_event_before_the_days_count_and_only_once(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path, y = self._file(tmp_path)
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert self._events() == [
            (date(y, 2, 1), "set_quantity", D(10), None, "import"),
            (date(y, 3, 1), "buy", D(4), "none", "import"),
            (date(y, 3, 1), "set_quantity", D(16), None, "import"),
            (date(y, 4, 1), "transfer_out", D(3), None, "import"),
            (date(y, 5, 1), "buy", D("1.5"), "none", "import"),
            (date(y, 5, 1), "set_quantity", D(13), None, "import"),
        ]
        with db.get_sessionmaker()() as session:
            (audit,) = session.execute(
                select(AuditLog.before_after).where(AuditLog.action == "position.import")
            ).scalars()
        assert audit["after"]["in_kind"] == 3 and audit["after"]["events"] == 6
        before = _counts()
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _counts() == before
        assert len(self._events()) == 6

    def test_performance_counts_them_as_money_added(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path, y = self._file(tmp_path)
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        resp = admin_client.get(
            "/investments/performance",
            params={
                "account": account_id,
                "start": date(y, 2, 2).isoformat(),
                "end": date(y, 5, 31).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text
        figures = resp.json()["figures"]
        # 4 shares in, 3 out and 1.5 in, at a close of 10; the trades from
        # cash are inside, and nothing moved the price.
        assert D(figures["money_added"]) == D("25.0000")
        assert D(figures["market_gain"]) == 0

    @staticmethod
    def _standing() -> list[tuple[date, str, Decimal]]:
        """The events that count, in the timeline's order."""
        with db.get_sessionmaker()() as session:
            (position_id,) = session.execute(select(Position.id)).scalars()
            rows = projection.position_events(session, [position_id])[position_id]
            facts = holdings_core.effective_events([projection.event_fact(r) for r in rows])
        return [(e.occurred_on, e.kind, e.quantity) for e in facts]

    def test_a_reimport_over_counts_recorded_before_takes_the_counts_out(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A file imported before shares added and removed were their own
        events: re-imported, the day's stored count is reversed so the
        removal goes before it, and nothing goes below zero."""
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        fund = file.add_security(FUND, "EXA")
        file.add_action(account, fund, date(y, 2, 1), store.BUY, units="100", amount="-1000")
        file.add_action(account, fund, date(y, 3, 1), store.REMOVE_SHARES, units="-60")
        file.add_action(account, fund, date(y, 3, 1), store.SELL, units="-40", amount="400")
        file.add_quote(fund, date(y, 2, 1), "10")
        path = file.close()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        with monkeypatch.context() as patched:
            patched.setattr(quicken.FilePosition, "in_kind", lambda self: {})
            assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert self._standing() == [
            (date(y, 2, 1), "set_quantity", D(100)),
            (date(y, 3, 1), "set_quantity", D(0)),
        ]
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["conflicts"] == []
        assert self._standing() == [
            (date(y, 2, 1), "set_quantity", D(100)),
            (date(y, 3, 1), "transfer_out", D(60)),
            (date(y, 3, 1), "set_quantity", D(0)),
        ]
        before = _counts()
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _counts() == before

    @staticmethod
    def _split_day(folder: Path, ratio: tuple[str, str], rows: list[str]) -> tuple[Path, date]:
        """100 shares at 10, then a day with ``rows`` in file order: "split",
        or the shares added (+) or removed (-)."""
        y = _year()
        day = date(y, 3, 1)
        file = store.InvestmentStore(folder)
        account = file.add_account("Brokerage One")
        fund = file.add_security(FUND, "EXA")
        file.add_action(account, fund, date(y, 2, 1), store.BUY, units="100", amount="-1000")
        for row in rows:
            if row == "split":
                file.add_action(account, fund, day, 0, ratio=ratio)
            else:
                action = store.REMOVE_SHARES if row.startswith("-") else store.ADD_SHARES
                file.add_action(account, fund, day, action, units=row)
        file.add_quote(fund, date(y, 2, 1), "10")
        file.add_quote(fund, day, "5")
        return file.close(), day

    @pytest.mark.parametrize(
        ("ratio", "rows", "event"),
        [
            (("2", "1"), ["split", "-60"], ("transfer_out", D(60))),
            (("2", "1"), ["split", "-150"], ("transfer_out", D(150))),
            (("2", "1"), ["split", "-200"], ("transfer_out", D(200))),
            # More than the file held (its count goes below zero): what was held.
            (("2", "1"), ["split", "-250"], ("transfer_out", D(200))),
            (("1", "2"), ["split", "-60"], ("transfer_out", D(50))),
            (("2", "1"), ["split", "10"], ("buy", D(10))),
            # Listed before the split: counted in shares from before it.
            (("2", "1"), ["-60", "split"], ("transfer_out", D(120))),
            (("2", "1"), ["-100", "split"], ("transfer_out", D(200))),
            (("1", "2"), ["-60", "split"], ("transfer_out", D(30))),
            (("2", "1"), ["10", "split"], ("buy", D(20))),
        ],
    )
    def test_on_a_split_day_they_are_shares_after_the_split(
        self,
        admin_client: TestClient,
        tmp_path: Path,
        ratio: tuple[str, str],
        rows: list[str],
        event: tuple[str, Decimal],
    ) -> None:
        """A split applies before the day's other events (#624), so what came
        or went that day is in shares after it, and a removal may take more
        than the day began with (#1705). It gives the day's count by itself."""
        path, day = self._split_day(tmp_path / "data", ratio, rows)
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["conflicts"] == []
        assert self._standing() == [
            (day.replace(month=2), "set_quantity", D(100)),
            (day, "split", D(0)),
            (day, *event),
        ]
        before = _counts()
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _counts() == before

    @staticmethod
    def _performance(client: TestClient, account_id: str, day: date) -> tuple[Decimal, Decimal]:
        """Money added and market gain from the purchase to the end of
        ``day``'s month."""
        resp = client.get(
            "/investments/performance",
            params={
                "account": account_id,
                "start": day.replace(month=2, day=2).isoformat(),
                "end": day.replace(day=31).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text
        figures = resp.json()["figures"]
        return D(figures["money_added"]), D(figures["market_gain"])

    @pytest.mark.parametrize(
        ("rows", "event", "count", "money_added"),
        [
            # No split event comes first, so more than the 100 held the day
            # before would go below zero; the day's count gives the rest.
            (["split", "-150"], ("transfer_out", D(100)), "50.00001", "-500"),
            # Listed before the split: still in shares after it, because the
            # day's price (5) is one. 60 shares at 10 were 600, not 300.
            (["-60", "split"], ("transfer_out", D(100)), "80.000004", "-500"),
            (["10", "split"], ("buy", D("20.000001")), "220.000011", "100.0000"),
        ],
    )
    def test_on_a_day_whose_split_is_folded(
        self,
        admin_client: TestClient,
        tmp_path: Path,
        rows: list[str],
        event: tuple[str, Decimal],
        count: str,
        money_added: str,
    ) -> None:
        path, day = self._split_day(tmp_path / "data", ("2.0000001", "1"), rows)
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["conflicts"] == []
        assert result["accounts"][0]["plan"]["splits_folded"] == 1
        assert self._standing() == [
            (day.replace(month=2), "set_quantity", D(100)),
            (day, *event),
            (day, "set_quantity", D(count)),
        ]
        assert self._performance(admin_client, account_id, day)[0] == D(money_added)
        before = _counts()
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _counts() == before

    def test_a_reimport_corrects_a_removal_recorded_too_small_on_a_split_day(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What an import recorded when it took at most the count from before
        the split (#1705): the same file again replaces the removal and takes
        the recount out, so no loss stands for the rest of the shares."""
        path, day = self._split_day(tmp_path / "data", ("2", "1"), ["split", "-150"])
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}

        with monkeypatch.context() as patched:
            patched.setattr(quicken.FilePosition, "in_kind", lambda self: {day: D(-100)})
            assert _post(admin_client, IMPORT, path, request).status_code == 200
        bought = (day.replace(month=2), "set_quantity", D(100))
        assert self._standing() == [
            bought,
            (day, "split", D(0)),
            (day, "transfer_out", D(100)),
            (day, "set_quantity", D(50)),
        ]
        assert self._performance(admin_client, account_id, day) == (D(-500), D(-250))
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["conflicts"] == []
        assert self._standing() == [bought, (day, "split", D(0)), (day, "transfer_out", D(150))]
        assert self._performance(admin_client, account_id, day) == (D(-750), D(0))
        before = _counts()
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _counts() == before

    def test_a_changed_quantity_replaces_the_event_recorded_before(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        y = _year()

        def write(added: str, name: str) -> Path:
            file = store.InvestmentStore(tmp_path / name)
            account = file.add_account("Brokerage One")
            fund = file.add_security(FUND, "EXA")
            file.add_action(account, fund, date(y, 2, 1), store.BUY, units="10", amount="-100")
            file.add_action(account, fund, date(y, 3, 1), store.ADD_SHARES, units=added)
            file.add_quote(fund, date(y, 2, 1), "10")
            return file.close()

        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        assert _post(admin_client, IMPORT, write("4", "first"), request).status_code == 200
        assert _post(admin_client, IMPORT, write("5", "second"), request).status_code == 200
        assert self._standing() == [
            (date(y, 2, 1), "set_quantity", D(10)),
            (date(y, 3, 1), "buy", D(5)),
        ]


class TestCash:
    """Issue #841: an investment account's cash is the file's, its total is
    cash plus holdings, and the trades' cash is never spending or income."""

    def test_cash_equals_the_files_at_every_step(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        """Contribution in, buys, a dividend paid in cash, a reinvested
        dividend, a fee, sells, proceeds out: after both imports the cash is
        the file's on every day it moved, and the total is cash plus
        holdings."""
        for path, rows, value_of in (
            ("assets.brokerage_one", history.brokerage_cash, history.fund_value),
            ("assets.old_plan", history.plan_cash, history.plan_value),
        ):
            for day in sorted({d for d, _a, _w in rows}):
                if day >= history.plan_closed_on and path == "assets.old_plan":
                    continue
                expected = history.cash_on(rows, day)
                assert _cash(path, day) == expected, (path, day)
                assert _value(admin_client, path, day) == expected + value_of(day), (path, day)
        assert history.cash_on(history.brokerage_cash, today()) == D("411.72")
        assert _cash("assets.brokerage_one", today()) == D("411.72")

    def test_this_import_alone_is_short_by_the_register_transfers(
        self, admin_client: TestClient, history: History
    ) -> None:
        """Without the register import the account holds only its own rows:
        the report says by how much, and whose the rest is."""
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        result = _post(admin_client, IMPORT, history.path, request).json()
        plan = result["accounts"][0]["plan"]
        assert plan["cash"]["register_transfers"] == 2
        assert plan["cash"]["register_transfers_total"] == "1200.00"
        assert _cash("assets.brokerage_one", today()) == D("411.72") - D("1200.00")
        (account,) = result["reconciliation"]["accounts"]
        assert account["cash_reproduced"] is False
        last = account["balances"][-1]
        assert last["file_register_transfers"] == "1200.00"
        assert last["cash_difference"] == "-1200.00"

    def test_the_rows_it_books(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        y = history.year
        assert imported["securities_days_recorded"] == 5 + 3
        assert imported["income_rows_recorded"] == 2
        assert imported["other_cash_rows_recorded"] == 1
        assert imported["transfers_recorded"] == imported["handovers_recorded"] == 0
        with db.get_sessionmaker()() as session:
            rows = session.execute(
                select(Transaction, Posting.amount, Account.path)
                .join(Posting, Posting.transaction_id == Transaction.id)
                .join(Account, Account.id == Posting.account_id)
                .where(Transaction.content_hash.is_not(None))
                .order_by(Transaction.date, Posting.amount)
            ).all()
            booked: dict[tuple[date, str], dict[str, Decimal]] = {}
            for tx, amount, path in rows:
                assert tx.status == "posted" and tx.origin == "import"
                booked.setdefault((tx.date, tx.description or ""), {})[path] = D(amount)
        # One row per trade day against equity.securities, its net cash.
        trades = {
            day: legs
            for (day, description), legs in booked.items()
            if description == "Securities trades"
        }
        assert {
            day: legs["assets.brokerage_one"]
            for day, legs in trades.items()
            if "assets.brokerage_one" in legs
        } == {
            date(y, 1, 10): D("-1000"),
            date(y, 2, 14): D("-605"),
            date(y, 3, 20): D("390"),
            date(y, 4, 15): D("-12.35"),  # the reinvested dividend bought shares
            date(y + 1, 2, 10): D("437.35"),
        }
        assert all(
            set(legs) - {"assets.brokerage_one", "assets.old_plan"} == {"equity.securities"}
            for legs in trades.values()
        )
        # Income as the file has it, one row per file row.
        assert booked[(date(y, 9, 15), f"Dividend Income: {FUND}")] == {
            "assets.brokerage_one": D("14.37"),
            "income.dividends": D("-14.37"),
        }
        assert booked[(date(y, 4, 15), f"Dividend Income: {FUND} (reinvested)")] == {
            "assets.brokerage_one": D("12.35"),
            "income.dividends": D("-12.35"),
        }
        # Any other cash row under the file's category.
        assert booked[(date(y, 10, 1), "Example Broker")] == {
            "assets.brokerage_one": D("-25"),
            "expenses.fees": D("25"),
        }

    def test_income_reports_show_the_dividends_and_never_the_trades(
        self, admin_client: TestClient, history: History, imported: dict[str, Any]
    ) -> None:
        from purser.ledger.reporting import category_rollup, spending_summary

        with db.get_sessionmaker()() as session:
            dividends = category_rollup(session, subtree="income.dividends")
            assert abs(dividends["total"]) == D("26.72") and dividends["transaction_count"] == 2
            # Everything income or spending in this ledger: the dividends, the
            # checking account's opening balance and the fee. Not one cent of
            # the 4,244.70 of trades.
            assert abs(category_rollup(session, subtree="income")["total"]) == D("5026.72")
            assert abs(category_rollup(session, subtree="expenses")["total"]) == D("25")
            groups = spending_summary(session, group_by="category", limit=50)
            paths = {group["key"] for group in groups["groups"]}
            assert not any(str(path).startswith("equity") for path in paths)
            for month in spending_summary(session, group_by="month", limit=50)["groups"]:
                assert abs(D(month["total"])) < D("1000")  # no trade day is in a month

    def test_categories_and_the_category_map(
        self, admin_client: TestClient, history: History
    ) -> None:
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request: dict[str, Any] = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        categories = {c["file_category"]: c for c in preview["categories"]}
        assert categories["Fees"] == {
            "file_category": "Fees",
            "path": "expenses.fees",
            "exists": False,
            "rows": 1,
            "total": "-25.00",
        }
        assert categories["Dividend Income"]["path"] == "income.dividends"
        assert categories["Dividend Income"]["rows"] == 2
        request["category_map"] = {"Fees": "expenses.investing.fees"}
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        assert {c["path"] for c in preview["categories"]} == {
            "expenses.investing.fees",
            "income.dividends",
        }
        result = _post(admin_client, IMPORT, history.path, request).json()
        assert all(c["exists"] for c in result["categories"])
        paths = {a["path"] for a in admin_client.get("/categories").json()}
        assert "expenses.investing.fees" in paths and "expenses.fees" not in paths

    def test_a_day_whose_trades_changed_is_reported_not_doubled(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        y = _year()
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        for folder, second_buy in (("one", False), ("two", True)):
            (tmp_path / folder).mkdir()
            file = store.InvestmentStore(tmp_path / folder / "data")
            account = file.add_account("Brokerage One")
            fund = file.add_security(FUND, "EXA")
            file.add_action(account, fund, date(y, 2, 1), store.BUY, units="3", amount="-300")
            if second_buy:  # the person found a trade they had not entered
                file.add_action(account, fund, date(y, 2, 1), store.BUY, units="1", amount="-100")
            resp = _post(admin_client, IMPORT, file.close(), request)
            assert resp.status_code == 200, resp.text
        plan = resp.json()["accounts"][0]["plan"]
        assert plan["cash"]["changed_days"] == [date(y, 2, 1).isoformat()]
        assert resp.json()["cash_rows_recorded"] == 0
        # The shares follow the file; the day's cash row stays as first booked.
        assert _cash("assets.brokerage_one", today()) == D("-300")
        with db.get_sessionmaker()() as session:
            held = (
                session.execute(
                    select(PositionEvent.quantity).order_by(PositionEvent.created_at.desc())
                )
                .scalars()
                .first()
            )
        assert held == D("4")


class TestSeveralAccounts:
    def _file(self, tmp_path: Path) -> Path:
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        first = file.add_account("Brokerage One")
        second = file.add_account("Brokerage Two", "RETIREMENTIRA")
        fund = file.add_security(FUND, "EXA")
        file.add_action(first, fund, date(y, 2, 1), store.BUY, units="3", amount="-300")
        file.add_action(second, fund, date(y, 3, 1), store.BUY, units="2", amount="-220")
        file.add_transfer(first, second, date(y, 4, 1), "50.00", arrives=date(y, 4, 3))
        file.add_action(second, None, date(y, 5, 1), store.INTEREST, amount="1.25")
        file.add_quote(fund, date(y, 2, 1), "100")
        file.add_quote(fund, date(y, 3, 1), "110")
        return file.close()

    def test_two_file_accounts_can_be_one_purser_account(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """One real account kept as two in Quicken: holdings and cash add
        up, the money moved between the two moves nothing, and the report
        compares their sum."""
        y = _year()
        path = self._file(tmp_path)
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {
            "account_map": {
                "Brokerage One": "assets.brokerage_one",
                "Brokerage Two": "assets.brokerage_one",
            }
        }
        resp = _post(admin_client, IMPORT, path, request)
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert result["positions_created"] == 1 and result["transfers_recorded"] == 0
        plans = [a["plan"] for a in result["accounts"]]
        assert plans[0] == plans[1]
        assert plans[0]["file_accounts"] == ["Brokerage One", "Brokerage Two"]
        assert plans[0]["cash"]["internal_transfers"] == 2  # its two sides
        assert _holdings(admin_client, "assets.brokerage_one", date(y, 2, 1)) == D("300")
        assert _holdings(admin_client, "assets.brokerage_one", date(y, 3, 1)) == D("550")
        assert _cash("assets.brokerage_one", today()) == D("-300") + D("-220") + D("1.25")
        (account,) = result["reconciliation"]["accounts"]
        assert account["file_accounts"] == ["Brokerage One", "Brokerage Two"]
        assert account["cash_reproduced"] is True
        assert account["balances"][-1]["file_cash"] == "-518.75"
        assert _post(admin_client, IMPORT, path, request).json()["cash_rows_recorded"] == 0

    def test_a_transfer_between_two_investment_accounts(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """The register import never sees it (both sides are investment
        accounts), so it is this import's: one transfer, written once."""
        y = _year()
        path = self._file(tmp_path)
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        _brokerage(admin_client, "Brokerage Two", "assets.brokerage_two")
        request = {
            "account_map": {
                "Brokerage One": "assets.brokerage_one",
                "Brokerage Two": "assets.brokerage_two",
            }
        }
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["transfers_recorded"] == 1
        assert _cash("assets.brokerage_one", today()) == D("-350")
        assert _cash("assets.brokerage_two", today()) == D("-220") + D("50") + D("1.25")
        assert _cash("assets.brokerage_two", date(y, 4, 1)) == D("-170")  # the sender's day
        for account in result["reconciliation"]["accounts"]:
            assert account["cash_reproduced"] is True
        before = _counts()
        again = _post(admin_client, IMPORT, path, request).json()
        assert again["cash_rows_recorded"] == 0 and _counts() == before

    def test_a_transfer_to_an_account_left_out_is_one_row(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self._file(tmp_path)
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        result = _post(admin_client, IMPORT, path, request).json()
        assert result["transfers_recorded"] == 0
        assert result["accounts"][0]["plan"]["cash"]["rows_to_record"] == 0
        assert _cash("assets.brokerage_one", today()) == D("-350")
        with db.get_sessionmaker()() as session:
            descriptions = set(
                session.execute(
                    select(Transaction.description).where(Transaction.content_hash.is_not(None))
                ).scalars()
            )
        assert "Transfer: Brokerage Two" in descriptions


class TestDownloadedSplits:
    def test_a_downloaded_split_with_no_split_entered_is_listed(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """Quicken downloads splits with the quotes and applies none. One
        dated while the account held the security, with no split entered,
        is shown so the person can decide; one the file records is not."""
        y = _year()
        file = store.InvestmentStore(tmp_path / "data")
        account = file.add_account("Brokerage One")
        missed = file.add_security(FUND, "EXA")
        entered = file.add_security("EXAMPLE FUND B", "EXB")
        never_held = file.add_security("EXAMPLE FUND C", "EXC")
        file.add_action(account, missed, date(y, 2, 1), store.BUY, units="3")
        file.add_action(account, entered, date(y, 2, 1), store.BUY, units="5")
        file.add_action(account, entered, date(y, 6, 3), 0, ratio=("2", "1"))
        file.add_split(missed, date(y, 6, 3), ("1", "0.05"))  # 20 for 1, as downloaded
        file.add_split(missed, date(y, 1, 5), ("3", "1"))  # before it was held
        file.add_split(entered, date(y, 6, 3), ("2", "1"))
        file.add_split(never_held, date(y, 6, 3), ("2", "1"))
        preview = _post(admin_client, PREVIEW, file.close()).json()
        assert preview["downloaded_splits"] == [
            {
                "file_account": "Brokerage One",
                "security": FUND,
                "symbol": "EXA",
                "on": date(y, 6, 3).isoformat(),
                "ratio": "20:1",
                "shares_before": "3.0000000000",
                "mapped": False,
            }
        ]


# ---------------------------------------------------------------------------
# Property: any history imports to the file's own counts, and imports once
# ---------------------------------------------------------------------------

_units = st.decimals(min_value=D("-40"), max_value=D("60"), places=8).filter(lambda u: u != 0)
_ratios = st.sampled_from([(2, 1), (3, 2), (1, 4), (10, 1), (1, 10)])
_rows = st.lists(
    st.tuples(st.integers(min_value=5, max_value=400), _units | _ratios), min_size=1, max_size=14
)
_quotes = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=400),
        st.decimals(min_value=D("0.5"), max_value=D("900"), places=4),
    ),
    max_size=12,
)
_files = st.lists(st.tuples(_rows, _quotes), min_size=1, max_size=3)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(_files)
def test_any_history_imports_to_the_files_counts_and_only_once(
    migrated_engine: Engine,
    spec: list[tuple[list[tuple[int, Any]], list[tuple[int, Decimal]]]],
) -> None:
    """Whatever the file holds: every position ends each day with the file's
    count (zero where the file's is below zero), a held security with a close
    that day is worth its shares times that close, and the same import again
    writes no row."""
    start = today() - timedelta(days=410)
    tag = uuid.uuid4().hex[:8].upper()
    with tempfile.TemporaryDirectory() as folder, db.get_sessionmaker()() as session:
        file = store.InvestmentStore(Path(folder) / "data")
        file_account = file.add_account(f"Brokerage {tag}")
        expected: dict[str, dict[date, Decimal]] = {}
        closes: dict[str, dict[date, Decimal]] = {}
        cash_by_day: dict[date, Decimal] = {}
        for index, (rows, quotes) in enumerate(spec):
            symbol = f"P{tag}{index}"
            security = file.add_security(f"EXAMPLE FUND {tag} {index}", symbol)
            running = Fraction(0)
            counts: dict[date, Decimal] = {}
            for offset, what in sorted(rows, key=lambda row: row[0]):
                day = start + timedelta(days=offset)
                if isinstance(what, tuple):
                    file.add_action(
                        file_account, security, day, 0, ratio=(str(what[0]), str(what[1]))
                    )
                    exact = running * Fraction(what[0], what[1])
                else:
                    spent = (-what * D("7.31")).quantize(D("0.01"))
                    file.add_action(
                        file_account, security, day, store.BUY, units=str(what), amount=str(spent)
                    )
                    cash_by_day[day] = cash_by_day.get(day, D(0)) + spent
                    exact = running + Fraction(what)
                places = 10**6 if isinstance(what, tuple) else 10**10
                running = Fraction(round(exact * places), places)
                counts[day] = max(D(running.numerator) / D(running.denominator), D(0))
            expected[symbol] = counts
            closes[symbol] = {}
            for offset, close in quotes:
                closes[symbol][start + timedelta(days=offset)] = close
            for day, close in closes[symbol].items():
                file.add_quote(security, day, str(close))
        source = quicken.read(file.close())
        assert all(p.lots_agree() for p in source.positions.values())

        account = ledger.create_account(
            session,
            name="Broker",
            type_="brokerage",
            path=f"assets.broker_{tag.lower()}",
            actor_token_id=None,
        )
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        request = {f"Brokerage {tag}": str(account.id)}
        first = quicken_investments.commit(session, source, account_map=request, token=None)
        assert first["conflicts"] == []

        def rows_written() -> tuple[int, ...]:
            return (
                session.execute(
                    select(func.count())
                    .select_from(Posting)
                    .where(Posting.account_id == account.id)
                ).scalar_one(),
                session.execute(
                    select(func.count())
                    .select_from(PositionEvent)
                    .join(Position, Position.id == PositionEvent.position_id)
                    .where(Position.account_id == account.id)
                ).scalar_one(),
                session.execute(
                    select(func.count())
                    .select_from(SecurityPrice)
                    .where(SecurityPrice.symbol.in_(list(expected)))
                ).scalar_one(),
                session.execute(
                    select(func.count())
                    .select_from(HoldingsSnapshot)
                    .where(HoldingsSnapshot.account_id == account.id)
                ).scalar_one(),
            )

        written = rows_written()
        # One securities row per day whose trades moved cash, and the
        # account's cash is the file's on every such day.
        moved = {day: amount for day, amount in cash_by_day.items() if amount != 0}
        assert first["securities_days_recorded"] == written[0] == len(moved)
        running_cash = D(0)
        for day in sorted(moved):
            running_cash += moved[day]
            booked = session.execute(
                select(func.coalesce(func.sum(Posting.amount), 0))
                .join(Transaction, Transaction.id == Posting.transaction_id)
                .where(Posting.account_id == account.id, Transaction.date <= day)
            ).scalar_one()
            assert D(booked) == running_cash, day
        for symbol, counts in expected.items():
            position = session.execute(
                select(Position).where(Position.account_id == account.id, Position.symbol == symbol)
            ).scalar_one_or_none()
            if position is None:
                assert not any(counts.values())  # it never held a share
                continue
            events = projection.position_events(session, [position.id])[position.id]
            timeline = holdings_core.Timeline(
                holdings_core.quantity_timeline([projection.event_fact(e) for e in events])
            )
            held = D(0)
            day = start
            while day <= today():
                held = counts.get(day, held)
                assert timeline.quantity_on(day) == held, (symbol, day)
                if held > 0 and day in closes[symbol]:
                    value = session.execute(
                        select(HoldingsSnapshot.market_value).where(
                            HoldingsSnapshot.account_id == account.id,
                            HoldingsSnapshot.as_of == day,
                            HoldingsSnapshot.symbol == symbol,
                        )
                    ).scalar_one()
                    close = closes[symbol][day].quantize(D("0.0000000001"))
                    assert value == (held * close).quantize(MONEY), (symbol, day)
                day += timedelta(days=1)

        again = quicken_investments.commit(session, source, account_map=request, token=None)
        assert again["quantities_recorded"] == again["splits_recorded"] == 0
        assert again["closes_recorded"] == again["closes_replaced"] == 0
        assert again["positions_created"] == again["cash_rows_recorded"] == 0
        assert rows_written() == written
        session.rollback()


def test_record_closes_is_an_upsert_that_reprojects_once(db_session: Any) -> None:
    """``prices.record_closes`` on its own: new closes value the holders,
    a different close replaces, and the same closes again write nothing."""
    session = db_session
    symbol = f"C{uuid.uuid4().hex[:8].upper()}"
    account = ledger.create_account(
        session,
        name="Broker",
        type_="brokerage",
        path=f"assets.broker_{symbol.lower()}",
        actor_token_id=None,
    )
    ledger.update_account(
        session, account_id=account.id, holdings_source="manual", actor_token_id=None
    )
    first = today() - timedelta(days=20)
    quicken_investments.history.apply(
        session,
        account,
        [
            quicken_investments.history.plan(
                session,
                account,
                symbol,
                "EXAMPLE FUND",
                [quicken_investments.history.Step(first, D("3"))],
            )
        ],
        token=None,
        today=today(),
        source_note="test",
    )
    closes = {symbol: {first: D("10"), first + timedelta(days=5): D("12")}}
    stored = prices.record_closes(session, closes, token=None, source_note="test")
    assert (stored.new, stored.changed, stored.unchanged) == (2, 0, 0)
    assert stored.earliest == {symbol: first} and stored.accounts == 1

    def value(day: date) -> Decimal:
        return networth.holdings_addends(session, [account.id], day)[account.id][0]

    assert value(first) == D("30") and value(today()) == D("36")
    again = prices.record_closes(session, closes, token=None, source_note="test")
    assert (again.new, again.changed, again.unchanged) == (0, 0, 2) and again.earliest == {}
    closes[symbol][first + timedelta(days=5)] = D("13")
    replaced = prices.record_closes(session, closes, token=None, source_note="test")
    assert (replaced.new, replaced.changed, replaced.unchanged) == (0, 1, 1)
    assert value(today()) == D("39") and value(first) == D("30")
    with pytest.raises(LedgerError):
        prices.record_closes(
            session, {symbol: {today() + timedelta(days=1): D("1")}}, token=None, source_note="t"
        )
    session.rollback()


class TestTheWholeFileInOneRequest:
    """The register import takes the investment half in its own request:
    one call, one transaction, every transfer between a register and an
    investment account written with both its sides, and the investment
    accounts' cash equal to the file's without any later run."""

    def _request(self) -> dict[str, Any]:
        return {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Brokerage One": {"create": {"type": "brokerage"}},
                "Old Plan": {"create": {"path": "assets.old_plan"}},
            },
            "category_map": {"Fees": "expenses.investing.fees"},
            "investments": {"security_map": {PLAN_FUND: "EXPLAN"}},
            "close_closed": True,
        }

    def test_one_request_brings_registers_holdings_and_cash(
        self, admin_client: TestClient, history: History
    ) -> None:
        preview = _post(admin_client, "/import/quicken/preview", history.path, self._request())
        assert preview.status_code == 200, preview.text
        # No register row is a fee: the investment half's are (#1728).
        unmatched = "category_map_unmatched"
        assert unmatched not in {w["code"] for w in preview.json()["warnings"]}
        half = preview.json()["investments"]
        assert half["requires_admin"] is True
        plans = {a["file_account"]: a["plan"] for a in half["accounts"]}
        assert plans["Brokerage One"]["will_create"]["path"] == "assets.brokerage_one"
        assert plans["Old Plan"]["cash"]["rows_to_record"] == 3
        # With the register half's transfers counted, the plan ends at zero
        # and the preview says it closes (#889, #901).
        assert plans["Old Plan"]["cash"]["register_planned"] == {"rows": 2, "total": "-300.00"}
        assert plans["Old Plan"]["closing"]["closes"] is True
        assert plans["Old Plan"]["closing"]["closed_on"] == history.plan_closed_on.isoformat()
        assert plans["Brokerage One"]["closing"] is None
        assert _counts()["transactions"] == _counts()["positions"] == 0

        resp = _post(admin_client, "/import/quicken", history.path, self._request())
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert unmatched not in {w["code"] for w in result["warnings"]}
        half = result["investments"]
        assert result["transfers_created"] == 4  # each with both its sides
        assert half["accounts_created"] == []  # the register half created them
        assert sorted(half["accounts_switched_to_manual"]) == [
            "assets.brokerage_one",
            "assets.old_plan",
        ]
        assert half["cash_rows_recorded"] == 8 + 3
        # Cash is the file's on every day it moved, in this one run.
        for path, rows, value_of in (
            ("assets.brokerage_one", history.brokerage_cash, history.fund_value),
            ("assets.old_plan", history.plan_cash, history.plan_value),
        ):
            for day in sorted({d for d, _a, _w in rows}):
                if path == "assets.old_plan" and day >= history.plan_closed_on:
                    continue
                assert _cash(path, day) == history.cash_on(rows, day), (path, day)
                assert _value(admin_client, path, day) == history.cash_on(rows, day) + value_of(day)
        # The report covers every account: the registers in the register
        # half's, the investment accounts and the whole file's net worth here.
        assert "Everyday Checking" in {a["file_account"] for a in result["reconciliation"]}
        report = half["reconciliation"]
        assert {tuple(a["file_accounts"]) for a in report["accounts"]} == {
            ("Brokerage One",),
            ("Old Plan",),
        }
        assert all(a["cash_reproduced"] for a in report["accounts"])
        for row in report["net_worth"]:
            assert row["difference"] == "0.00", row
        for account in report["accounts"]:
            for row in account["balances"]:
                assert row["file_total"] == row["purser_total"], row
        # The emptied plan is at zero and closed on the file's date.
        assert [c["account"] for c in half["closed"]] == ["assets.old_plan"]
        assert half["closed"][0]["closed_on"] == history.plan_closed_on.isoformat()
        assert _value(admin_client, "assets.old_plan", today()) == 0
        # The fee went where the request's own category_map says.
        paths = {a["path"] for a in admin_client.get("/categories").json()}
        assert "expenses.investing.fees" in paths

        # Again, mapped to the accounts that are there now: nothing.
        again = self._request()
        again["account_map"] = {
            "Everyday Checking": "assets.checking",
            "Brokerage One": "assets.brokerage_one",
            "Old Plan": "assets.old_plan",
        }
        before = _counts()
        second = _post(admin_client, "/import/quicken", history.path, again)
        assert second.status_code == 200, second.text
        half = second.json()["investments"]
        assert half["cash_rows_recorded"] == half["quantities_recorded"] == 0
        assert half["closes_recorded"] == 0 and _counts() == before

    def test_without_admin_neither_half_is_written(
        self, admin_client: TestClient, history: History
    ) -> None:
        """Creating an investment account makes its holdings entered in
        Purser, an admin's choice: a writer's request is refused whole, the
        registers included."""
        writer = _headers(admin_client, ["read", "write"])
        before = _counts()
        resp = _post(admin_client, "/import/quicken", history.path, self._request(), writer)
        assert resp.status_code == 403, resp.text
        assert "assets.brokerage_one" in resp.json()["detail"]
        assert _counts() == before
        # Without the investment half the same token imports the registers.
        registers = self._request()
        del registers["investments"]
        resp = _post(admin_client, "/import/quicken", history.path, registers, writer)
        assert resp.status_code == 200 and resp.json()["investments"] is None

    def test_the_cutoff_of_the_request_is_the_cash_cutoff(
        self, admin_client: TestClient, history: History
    ) -> None:
        cutoff = date(history.year, 9, 1)
        request = self._request()
        request["account_options"] = {"Brokerage One": {"cutoff": cutoff.isoformat()}}
        resp = _post(admin_client, "/import/quicken", history.path, request)
        assert resp.status_code == 200, resp.text
        plan = next(
            a["plan"]
            for a in resp.json()["investments"]["accounts"]
            if a["file_account"] == "Brokerage One"
        )
        assert plan["cash_cutoff"] == cutoff.isoformat() and plan["cutoff"] is None
        # Cash stops before the cutoff (both halves); holdings run on.
        eve = cutoff - timedelta(days=1)
        assert _cash("assets.brokerage_one", today()) == history.cash_on(
            history.brokerage_cash, eve
        )
        assert _holdings(admin_client, "assets.brokerage_one", today()) == history.fund_value(
            today()
        )

    def test_one_investment_account_found_and_one_created(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#945: the first run creates checking and the brokerage and leaves
        the plan out; the whole request then creates all three. The brokerage
        is found and the plan created, in the preview as in the commit, and
        both accounts end with the file's cash."""
        first = self._request()
        first["account_map"]["Old Plan"] = None
        resp = _post(admin_client, "/import/quicken", history.path, first)
        assert resp.status_code == 200, resp.text

        resp = _post(admin_client, "/import/quicken/preview", history.path, self._request())
        assert resp.status_code == 200, resp.text
        preview = resp.json()
        found = {a["name"]: a["found_created"] for a in preview["accounts"]}
        assert found["Brokerage One"] == "assets.brokerage_one" and found["Old Plan"] is None
        plans = {a["file_account"]: a["plan"] for a in preview["investments"]["accounts"]}
        assert plans["Brokerage One"]["account"] == "assets.brokerage_one"
        assert plans["Brokerage One"]["will_create"] is None
        assert plans["Brokerage One"]["quantities_to_record"] == 0
        assert plans["Old Plan"]["account"] is None
        assert plans["Old Plan"]["will_create"]["path"] == "assets.old_plan"
        assert plans["Old Plan"]["quantities_to_record"] > 0

        resp = _post(admin_client, "/import/quicken", history.path, self._request())
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert result["accounts_created"] == ["assets.old_plan"]
        assert result["accounts_found"] == ["assets.brokerage_one", "assets.checking"]
        assert result["investments"]["accounts_switched_to_manual"] == ["assets.old_plan"]
        for path, rows in (
            ("assets.brokerage_one", history.brokerage_cash),
            ("assets.old_plan", history.plan_cash),
        ):
            for day in sorted({d for d, _a, _w in rows}):
                assert _cash(path, day) == history.cash_on(rows, day), (path, day)
        year_end = date(history.year, 12, 31)
        assert _holdings(admin_client, "assets.old_plan", year_end) == history.plan_value(year_end)

    def test_the_same_request_twice_writes_nothing_the_second_time(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#945: the very request that created the accounts, ``create``
        entries and all, previews and applies again. Each entry finds the
        account its first run created (both halves), and the second run
        writes no row, lot, price, cash or archive."""
        first = _post(admin_client, "/import/quicken", history.path, self._request())
        assert first.status_code == 200, first.text
        before = _everything()
        assert before["positions"] and before["prices"] and before["archived"]

        resp = _post(admin_client, "/import/quicken/preview", history.path, self._request())
        assert resp.status_code == 200, resp.text
        preview = resp.json()
        found = {a["name"]: a["found_created"] for a in preview["accounts"]}
        assert found["Brokerage One"] == "assets.brokerage_one"
        assert found["Old Plan"] == "assets.old_plan"
        half = preview["investments"]
        assert half["requires_admin"] is False
        for account in half["accounts"]:
            plan = account["plan"]
            if plan is None:
                continue
            assert plan["will_create"] is None and plan["refusal"] is None
            assert plan["account"] in ("assets.brokerage_one", "assets.old_plan")
            assert plan["quantities_to_record"] == plan["splits_to_record"] == 0
            assert plan["cash"]["rows_to_record"] == 0
        for security in half["securities"]:
            assert security["closes"]["to_record"] == security["closes"]["to_replace"] == 0
        assert _everything() == before

        resp = _post(admin_client, "/import/quicken", history.path, self._request())
        assert resp.status_code == 200, resp.text
        again = resp.json()
        assert again["accounts_created"] == []
        assert again["accounts_found"] == [
            "assets.brokerage_one",
            "assets.checking",
            "assets.old_plan",
        ]
        assert again["imported"] == again["transfers_created"] == 0
        half = again["investments"]
        assert half["accounts_created"] == half["accounts_switched_to_manual"] == []
        assert half["positions_created"] == half["quantities_recorded"] == 0
        assert half["splits_recorded"] == half["closes_recorded"] == half["closes_replaced"] == 0
        assert half["cash_rows_recorded"] == 0 and half["closed"] == []
        assert _everything() == before


def test_one_command_brings_the_whole_file(
    admin_client: TestClient, history: History, tmp_path: Path, migrated_engine: Engine
) -> None:
    """``purser import-quicken``: the starting request it writes maps the
    investment accounts and asks for their half; one ``--apply`` then brings
    registers, holdings and cash in one transaction."""
    from typer.testing import CliRunner

    from purser.cli import app

    runner = CliRunner()
    request_file = tmp_path / "request.json"
    dry = runner.invoke(
        app, ["import-quicken", str(history.path), "--write-request", str(request_file)]
    )
    assert dry.exit_code == 0, dry.output
    request = json.loads(request_file.read_text())
    assert request["account_map"]["Brokerage One"] == {
        "create": {"name": "Brokerage One", "type": "brokerage", "path": "assets.brokerage_one"}
    }
    assert request["account_map"]["Old Plan"]["create"]["type"] == "brokerage"
    # A security without a ticker waits for its symbol.
    assert request["investments"] == {
        "security_map": {PLAN_FUND: ""},
        "account_options": {},
        "price_dates": "all",
        "replace_closes": False,
        "skip_providers": [],
    }
    refused = runner.invoke(
        app, ["import-quicken", str(history.path), "--request", str(request_file), "--apply"]
    )
    assert refused.exit_code == 1 and PLAN_FUND in refused.output
    assert _counts()["transactions"] == _counts()["positions"] == 0  # nothing of either half

    request["investments"]["security_map"][PLAN_FUND] = "EXPLAN"
    request["close_closed"] = True
    request_file.write_text(json.dumps(request))
    shown = runner.invoke(
        app, ["import-quicken", str(history.path), "--request", str(request_file)]
    )
    assert shown.exit_code == 0 and "Investment accounts:" in shown.output
    assert "Dry run" in shown.output and _counts()["transactions"] == 0
    applied = runner.invoke(
        app, ["import-quicken", str(history.path), "--request", str(request_file), "--apply"]
    )
    assert applied.exit_code == 0, applied.output
    assert "Investment accounts:" in applied.output
    assert "closed Old Plan (assets.old_plan) on " + history.plan_closed_on.isoformat() in (
        applied.output
    )
    assert "difference 0.00" in applied.output
    for path, rows in (
        ("assets.brokerage_one", history.brokerage_cash),
        ("assets.old_plan", history.plan_cash),
    ):
        assert _cash(path, today()) == history.cash_on(rows, today())
    year_end = date(history.year, 12, 31)
    assert _holdings(admin_client, "assets.brokerage_one", year_end) == history.fund_value(year_end)


def test_the_same_request_file_again_from_the_command_line(
    admin_client: TestClient, history: History, tmp_path: Path
) -> None:
    """#945 through ``purser import-quicken``: after ``--apply``, the same
    request file's dry run, a starting request written beside it, and a
    second ``--apply`` all succeed, and the second writes nothing."""
    from typer.testing import CliRunner

    from purser.cli import app

    runner = CliRunner()
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(TestTheWholeFileInOneRequest()._request()))
    command = ["import-quicken", str(history.path), "--request", str(request_file)]
    applied = runner.invoke(app, [*command, "--apply"])
    assert applied.exit_code == 0, applied.output
    before = _everything()

    dry = runner.invoke(app, command)
    assert dry.exit_code == 0, dry.output
    assert "-> assets.brokerage_one (created by an earlier run)" in dry.output
    assert "-> assets.old_plan (created by an earlier run)" in dry.output
    assert "Brokerage One (BROKERAGENORMAL) -> assets.brokerage_one" in dry.output
    assert "create assets." not in dry.output
    written = tmp_path / "starting.json"
    dry = runner.invoke(app, [*command, "--write-request", str(written)])
    assert dry.exit_code == 0, dry.output
    starting = json.loads(written.read_text())
    assert starting["account_map"]["Brokerage One"] == "assets.brokerage_one"
    assert starting["account_map"]["Old Plan"] == "assets.old_plan"
    assert _everything() == before

    again = runner.invoke(app, [*command, "--apply", "--json"])
    assert again.exit_code == 0, again.output
    result = json.loads(again.output)
    assert result["accounts_created"] == [] and len(result["accounts_found"]) == 3
    assert result["investments"]["cash_rows_recorded"] == 0
    assert result["investments"]["quantities_recorded"] == 0
    assert _everything() == before


# ---------------------------------------------------------------------------
# The second rehearsal's findings (#889, #894, #896 to #901)
# ---------------------------------------------------------------------------


def _fed_account(history: History) -> tuple[str, date]:
    """``Brokerage One`` as a feed account whose feed keeps its balance true:
    holdings from the feed since its first snapshot, which is returned."""
    account_id = ""
    with db.get_sessionmaker()() as session:
        made = ledger.create_account(
            session,
            name="Brokerage One",
            type_="brokerage",
            path="assets.brokerage_one",
            actor_token_id=None,
        )
        account_id = str(made.id)
        assert made.holdings_source == "feed" and made.balance_true_up
        first_feed = date(history.year + 1, 1, 15)
        for day, value in ((first_feed, "1234.00"), (first_feed + timedelta(days=30), "1300")):
            session.add(
                HoldingsSnapshot(
                    account_id=made.id,
                    as_of=day,
                    symbol="EXA",
                    quantity=D("28.75"),
                    market_value=D(value),
                )
            )
        session.commit()
    return account_id, first_feed


def _hand_row(path: str, day: date, amount: str) -> None:
    """A row a person entered on the account: income, posted."""
    with db.get_sessionmaker()() as session:
        category = ledger.ensure_category_path(session, "income.example_hand", actor_token_id=None)
        ledger.create_flat_transaction(
            session,
            account_ref=path,
            category_ref=str(category.id),
            amount=D(amount),
            date=day,
            description="Entered by hand",
            requested_status=core_ledger.Status.POSTED,
            origin=core_ledger.Origin.HUMAN,
            token=None,
        )
        session.commit()


def _handover_rows(path: str) -> list[tuple[date, Decimal]]:
    """The "Cash before the feed" rows on the account: day and amount. The
    description is encrypted at rest, so it is compared here."""
    with db.get_sessionmaker()() as session:
        rows = session.execute(
            select(Transaction, Posting.amount)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .join(Account, Account.id == Posting.account_id)
            .where(Account.path == path)
        ).all()
        return sorted(
            (tx.date, D(amount))
            for tx, amount in rows
            if tx.description == quicken_investments.HANDOVER_DESCRIPTION
        )


def _plan_of(result: dict[str, Any], name: str) -> dict[str, Any]:
    plan: dict[str, Any] = next(a["plan"] for a in result["accounts"] if a["file_account"] == name)
    return plan


class TestClosingAfterBothHalves:
    """#889: with ``close_closed``, an investment account the file marks
    closed is closed once both halves have written, and the preview says so.
    #900: its opening cash is equity, as the register half books one."""

    def _file(self, tmp_path: Path) -> tuple[Path, date]:
        y = _year()
        closed_on = date(y, 6, 30)
        file = store.InvestmentStore(tmp_path / "plan")
        plan = file.add_account("Old Plan", "DEFERREDCOMPRETIREMENT401K", closed_on=closed_on)
        checking = file.add_account("Everyday Checking", "CHECKING")
        fund = file.add_security("EXAMPLE FUND B", "EXB")
        withdrawal = file.add_category("Withdrawal", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "500.00", opening=True)
        # Funded only by rows inside itself: no transfer with a register.
        file.add_cash(plan, date(y, 1, 3), "1000.00", opening=True)
        file.add_action(plan, fund, date(y, 1, 10), store.BUY, units="10", amount="-1000")
        file.add_action(plan, fund, date(y, 3, 10), store.SELL, units="-10", amount="1200")
        file.add_cash(plan, date(y, 4, 1), "-1200.00", category=withdrawal, payee="Example Plan")
        file.add_quote(fund, date(y, 1, 10), "100")
        file.add_quote(fund, date(y, 3, 10), "120")
        return file.close(), closed_on

    def _request(self, *, again: bool = False) -> dict[str, Any]:
        account_map: dict[str, Any] = (
            {"Everyday Checking": "assets.checking", "Old Plan": "assets.old_plan"}
            if again
            else {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Old Plan": {"create": {"type": "brokerage"}},
            }
        )
        return {"account_map": account_map, "investments": {}, "close_closed": True}

    def test_an_account_closed_in_the_file_closes_after_both_halves(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path, closed_on = self._file(tmp_path)
        preview = _post(admin_client, "/import/quicken/preview", path, self._request())
        assert preview.status_code == 200, preview.text

        # The documented one request: the commit goes through (it was refused).
        resp = _post(admin_client, "/import/quicken", path, self._request())
        assert resp.status_code == 200, resp.text
        result = resp.json()
        # And the preview said what it would do.
        closing = _plan_of(preview.json()["investments"], "Old Plan")["closing"]
        assert closing == {
            "closes": True,
            "closed_on": closed_on.isoformat(),
            "reason": None,
            "detail": None,
            "balance": "0.00",
        }
        half = result["investments"]
        assert half["closed"] == [
            {
                "file_accounts": ["Old Plan"],
                "account": "assets.old_plan",
                "closed_on": closed_on.isoformat(),
            }
        ]
        assert half["left_open"] == []
        # The register half left it to the investment half: listed once.
        assert result["closed"] == [] and result["left_open"] == []
        account = next(
            a
            for a in admin_client.get("/accounts?include_closed=true").json()
            if a["path"] == "assets.old_plan"
        )
        assert account["closed_at"][:10] == closed_on.isoformat()
        assert _cash("assets.old_plan", today()) == 0

        # #900: the opening cash is equity, never income.
        with db.get_sessionmaker()() as session:
            legs = {
                path: D(total)
                for path, total in session.execute(
                    select(Account.path, func.sum(Posting.amount))
                    .join(Posting, Posting.account_id == Account.id)
                    .where(Account.path.in_(["equity.opening_balances", "income.opening_balances"]))
                    .group_by(Account.path)
                )
            }
        assert legs == {"equity.opening_balances": D("-1500.00")}  # the plan's and checking's

        # Again, mapped to what is there: nothing, and nothing to close.
        before = _counts()
        again = _post(admin_client, "/import/quicken", path, self._request(again=True))
        assert again.status_code == 200, again.text
        assert again.json()["investments"]["closed"] == []
        assert _counts() == before

    def test_opening_cash_is_equity_not_income(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """#900: this half alone books the plan's opening cash where the
        register half books an opening balance, never under income."""
        path, _closed_on = self._file(tmp_path)
        request = {"account_map": {"Old Plan": {"create": {}}}}
        resp = _post(admin_client, IMPORT, path, request)
        assert resp.status_code == 200, resp.text
        with db.get_sessionmaker()() as session:
            legs = {
                path: D(total)
                for path, total in session.execute(
                    select(Account.path, func.sum(Posting.amount))
                    .join(Posting, Posting.account_id == Account.id)
                    .where(Account.path.in_(["equity.opening_balances", "income.opening_balances"]))
                    .group_by(Account.path)
                )
            }
        assert legs == {"equity.opening_balances": D("-1000.00")}

    def test_the_preview_predicts_an_account_left_open(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """A plan closed in the file with cash still on it: the preview and
        the commit both leave it open, for that balance."""
        file = store.InvestmentStore(tmp_path / "short")
        plan = file.add_account(
            "Old Plan", "DEFERREDCOMPRETIREMENT401K", closed_on=date(_year(), 6, 30)
        )
        file.add_account("Everyday Checking", "CHECKING")
        file.add_cash(plan, date(_year(), 1, 3), "1000.00", opening=True)
        path = file.close()
        request = self._request()
        preview = _post(admin_client, "/import/quicken/preview", path, request).json()
        closing = _plan_of(preview["investments"], "Old Plan")["closing"]
        assert closing["closes"] is False and closing["reason"] == "balance"
        assert closing["balance"] == "1000.00"
        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        (left,) = resp.json()["investments"]["left_open"]
        assert left["reason"] == "balance" and left["balance"] == "1000.00"
        assert left["detail"] == closing["detail"]


class TestStartingBalance:
    def test_older_cash_rows_give_way_in_a_starting_balance(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#888 item 11: a brokerage account whose starting balance stands for
        everything before its horizon; the file's cash rows, all older, are
        part of that history, so no balance from the horizon on moves."""
        from purser import crypto, starting_balance
        from purser.feed import drift
        from purser.models import AccountStartingBalance, Connection, RawFetch

        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        horizon = today() - timedelta(days=30)
        with db.get_sessionmaker()() as session:
            account = ledger.account_by_path(session, "assets.brokerage_one")
            connection = Connection(status="active")
            session.add(connection)
            session.flush()
            fetch = RawFetch(
                connection_id=connection.id,
                content_hash=f"rf-888-{uuid.uuid4().hex}",
                payload_enc=crypto.encrypt("{}"),
            )
            session.add(fetch)
            session.flush()
            row = AccountStartingBalance(
                account_id=account.id,
                transaction_id=None,
                raw_fetch_id=fetch.id,
                balance_date=horizon,
                reported=D("700.00"),
                posted_before=D(0),
                pending_before=D(0),
                basis=drift.PENDING_INCLUSIVE,
                horizon=horizon,
                amount=D(0),
            )
            session.add(row)
            session.flush()
            starting_balance._write(
                session,
                account,
                row,
                amount=D("700.00"),
                on=horizon - timedelta(days=1),
                actor_token_id=None,
                reason=starting_balance.SET,
            )
            session.commit()
        assert _cash("assets.brokerage_one", today()) == D("700.00")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 200, resp.text
        assert resp.json()["cash_rows_recorded"] > 0
        assert _cash("assets.brokerage_one", today()) == D("700.00")
        assert _cash("assets.brokerage_one", horizon) == D("700.00")


class TestTheHandover:
    """#896: the handover takes out the file's cash and leaves the rows
    Purser held; the suggested cash cutoff is the first of those rows.
    #901: in one request, the preview's handover is the commit's."""

    def test_rows_purser_held_before_the_cutoff_stay(
        self, admin_client: TestClient, history: History
    ) -> None:
        from tests.test_qif import _seed_feed_flat

        _account, first_feed = _fed_account(history)
        _seed_feed_flat(
            account_path="assets.brokerage_one",
            when=first_feed,
            tag=f"c896-{uuid.uuid4().hex}",
            amount="50.00",
        )
        hand_day = first_feed - timedelta(days=4)
        _hand_row("assets.brokerage_one", hand_day, "100.00")
        assert _cash("assets.brokerage_one", first_feed) == D("150.00")
        cash_cutoff = first_feed - timedelta(days=3)  # after the hand-entered row
        request = {
            "account_map": {"Brokerage One": "assets.brokerage_one"},
            "account_options": {
                "Brokerage One": {
                    "cutoff": first_feed.isoformat(),
                    "cash_cutoff": cash_cutoff.isoformat(),
                }
            },
        }
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        plan = _plan_of(preview, "Brokerage One")
        assert plan["default_cash_cutoff"] == hand_day.isoformat()
        check = plan["cutoff_check"]
        assert check["first_feed_date"] == first_feed.isoformat()
        assert check["ledger_balance"] == "100.00"
        choices = {c["cutoff"]: c for c in check["choices"]}
        assert choices[hand_day.isoformat()]["suggested"] is True
        assert choices[hand_day.isoformat()]["held"] == {"rows": 0, "total": "0.00"}
        assert choices[cash_cutoff.isoformat()]["requested"] is True
        assert choices[cash_cutoff.isoformat()]["held"] == {"rows": 1, "total": "100.00"}
        own = history.cash_on(history.brokerage_cash, cash_cutoff - timedelta(days=1), OWN)
        assert D(plan["cash"]["handover"]) == -own

        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 200, resp.text
        assert _handover_rows("assets.brokerage_one") == [(cash_cutoff, -own)]
        # Before the cutoff, the file's cash and the row entered by hand ...
        eve = cash_cutoff - timedelta(days=1)
        assert _cash("assets.brokerage_one", eve) == own + D("100.00")
        # ... and from it on, exactly what the account held before the import.
        assert _cash("assets.brokerage_one", first_feed) == D("150.00")
        assert _cash("assets.brokerage_one", today()) == D("150.00")
        # Again: nothing.
        before = _counts()
        again = _post(admin_client, IMPORT, history.path, request).json()
        assert again["cash_rows_recorded"] == again["handovers_recorded"] == 0
        assert _counts() == before

        # One suggestion in both halves: the register half's for the account.
        whole = {
            "account_map": {
                "Everyday Checking": None,
                "Brokerage One": "assets.brokerage_one",
                "Old Plan": None,
            },
            "investments": {
                "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}}
            },
        }
        both = _post(admin_client, "/import/quicken/preview", history.path, whole).json()
        register = next(a for a in both["accounts"] if a["name"] == "Brokerage One")
        assert register["default_cutoff"] == hand_day.isoformat()
        assert register["cutoff_check"]["choices"][0]["suggested"] is True
        assert register["cutoff_check"]["choices"][0]["cutoff"] == hand_day.isoformat()
        assert (
            _plan_of(both["investments"], "Brokerage One")["default_cash_cutoff"]
            == hand_day.isoformat()
        )

    def test_a_cash_cutoff_after_the_feed_started_is_reported_and_the_cash_from_it_holds(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#925: a feed row five days into the feed, the cash cutoff thirty
        days after the feed's first day. Not refused: the preview names the
        file's rows it books beside the feed's, and from the cutoff on the
        account holds what it held before."""
        from tests.test_qif import _seed_feed_flat

        _account, first_feed = _fed_account(history)
        _seed_feed_flat(
            account_path="assets.brokerage_one",
            when=first_feed + timedelta(days=5),
            tag=f"c925-{uuid.uuid4().hex}",
            amount="5000.00",
        )
        cash_cutoff = first_feed + timedelta(days=30)
        before = {day: _cash("assets.brokerage_one", day) for day in (cash_cutoff, today())}
        request = {
            "account_map": {"Brokerage One": "assets.brokerage_one"},
            "account_options": {
                "Brokerage One": {
                    "cutoff": first_feed.isoformat(),
                    "cash_cutoff": cash_cutoff.isoformat(),
                }
            },
        }
        plan = _plan_of(_post(admin_client, PREVIEW, history.path, request).json(), "Brokerage One")
        assert plan["refusal"] is None
        assert plan["default_cash_cutoff"] == (first_feed + timedelta(days=5)).isoformat()
        (requested,) = [c for c in plan["cutoff_check"]["choices"] if c["requested"]]
        # The file's sell on the second month's tenth, inside the feed's days.
        in_window = [(d, a) for d, a, _w in history.brokerage_cash if first_feed <= d < cash_cutoff]
        assert in_window == [(date(history.year + 1, 2, 10), D("437.35"))]
        assert requested["overlap"] == {"rows": 1, "total": "437.35"}

        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 200, resp.text
        assert resp.json()["handovers_recorded"] == 1
        # From the cutoff on: what the account held before the import.
        assert {day: _cash("assets.brokerage_one", day) for day in before} == before
        # Between the feed's first row and the cutoff the account holds the
        # file's cash and the feed's rows side by side, as the preview said.
        eve = cash_cutoff - timedelta(days=1)
        assert _cash("assets.brokerage_one", eve) == history.cash_on(
            history.brokerage_cash, eve, OWN
        ) + D("5000.00")
        # The rows of those days and where they count: the feed's deposit as
        # its own income, the file's sell as the day's securities trades,
        # outside income and spending.
        with db.get_sessionmaker()() as session:
            booked = sorted(
                (tx.date, path)
                for tx, path in session.execute(
                    select(Transaction, Account.path)
                    .join(Posting, Posting.transaction_id == Transaction.id)
                    .join(Account, Account.id == Posting.account_id)
                    .where(
                        Account.is_virtual,
                        Transaction.status == "posted",
                        Transaction.date >= first_feed,
                        Transaction.date < cash_cutoff,
                        Transaction.id.in_(
                            select(Posting.transaction_id)
                            .join(Account, Account.id == Posting.account_id)
                            .where(Account.path == "assets.brokerage_one")
                        ),
                    )
                )
            )
        assert booked == [
            (first_feed + timedelta(days=5), "income.feed_seed"),
            (date(history.year + 1, 2, 10), "equity.securities"),
        ]

    def test_a_corrected_handover_row_is_read_at_its_corrected_amount(
        self, admin_client: TestClient, history: History
    ) -> None:
        """#925: a person corrects the handover row; the same request again
        reads the row's corrected amount, not the original's."""
        account_id, first_feed = _fed_account(history)
        request = {
            "account_map": {"Brokerage One": "assets.brokerage_one"},
            "account_options": {
                "Brokerage One": {
                    "cutoff": first_feed.isoformat(),
                    "cash_cutoff": first_feed.isoformat(),
                }
            },
        }
        resp = _post(admin_client, IMPORT, history.path, request)
        assert resp.status_code == 200, resp.text
        ((day, amount),) = _handover_rows("assets.brokerage_one")
        before = _cash("assets.brokerage_one", first_feed)
        with db.get_sessionmaker()() as session:
            (row_id,) = session.execute(
                select(Transaction.id).where(
                    Transaction.content_hash.in_(
                        quicken_investments._handover_hashes(uuid.UUID(account_id), day)
                    )
                )
            ).scalars()
        patched = admin_client.patch(
            f"/transactions/{row_id}", json={"amount": str(amount + D("100.00"))}
        )
        assert patched.status_code == 200, patched.text
        assert _cash("assets.brokerage_one", first_feed) == before + D("100.00")
        plan = _plan_of(_post(admin_client, PREVIEW, history.path, request).json(), "Brokerage One")
        assert D(plan["cash"]["handover"]) == D("-100.00")
        again = _post(admin_client, IMPORT, history.path, request).json()
        assert again["handovers_recorded"] == 1
        assert _cash("assets.brokerage_one", first_feed) == before

    def test_the_one_request_preview_counts_the_register_halfs_transfers(
        self, admin_client: TestClient, history: History
    ) -> None:
        _account, first_feed = _fed_account(history)
        request = {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Brokerage One": "assets.brokerage_one",
                "Old Plan": {"create": {"path": "assets.old_plan"}},
            },
            "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
            "investments": {
                "security_map": {PLAN_FUND: "EXPLAN"},
                "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
            },
        }
        preview = _post(admin_client, "/import/quicken/preview", history.path, request).json()
        cash = _plan_of(preview["investments"], "Brokerage One")["cash"]
        resp = _post(admin_client, "/import/quicken", history.path, request)
        assert resp.status_code == 200, resp.text
        assert resp.json()["investments"]["handovers_recorded"] == 1
        # The preview's handover is the one the commit books ...
        assert _handover_rows("assets.brokerage_one") == [(first_feed, D(cash["handover"]))]
        # ... because it counts the contribution from checking that the
        # register half books before the cutoff.
        assert cash["register_planned"] == {"rows": 1, "total": "2000.00"}
        eve = first_feed - timedelta(days=1)
        assert D(cash["handover"]) == -history.cash_on(history.brokerage_cash, eve)
        assert _cash("assets.brokerage_one", eve) == history.cash_on(history.brokerage_cash, eve)
        assert _cash("assets.brokerage_one", first_feed) == 0


class TestAFileRowLinkedAsATransfer:
    """#1220: linking a file's cash row with its other side voids the row and
    writes a transfer. The row's cash is still the file's, so the same request
    again plans and books nothing; a row counts once, whatever was done to it."""

    BROKERAGE = "assets.brokerage_one"
    CHECKING = "assets.everyday"

    def _account(self, first_feed: date) -> None:
        with db.get_sessionmaker()() as session:
            made = ledger.create_account(
                session,
                name="Brokerage One",
                type_="brokerage",
                path=self.BROKERAGE,
                actor_token_id=None,
            )
            session.add(
                HoldingsSnapshot(
                    account_id=made.id,
                    as_of=first_feed,
                    symbol="EXA",
                    quantity=D("1"),
                    market_value=D("10.00"),
                )
            )
            session.commit()

    def _file(self, tmp_path: Path, day: date, amount: str = "12.35") -> Path:
        file = store.InvestmentStore(tmp_path / f"linked-{uuid.uuid4().hex}")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        deposit = file.add_category("Deposit", store.INCOME)
        file.add_cash(brokerage, day, amount, category=deposit, payee="Example Sweep")
        return file.close()

    def _setup(
        self, client: TestClient, tmp_path: Path, amount: str = "12.35"
    ) -> tuple[Path, dict[str, Any], date]:
        """The feed account, a checking account, the file and its request;
        the file's row is dated ten days before the cutoff."""
        first_feed = date(_year() + 1, 1, 15)
        self._account(first_feed)
        made = client.post(
            "/accounts", json={"name": "Everyday", "type": "checking", "path": self.CHECKING}
        )
        assert made.status_code == 201, made.text
        day = first_feed - timedelta(days=10)
        return self._file(tmp_path, day, amount), self._request(first_feed), day

    def _request(self, first_feed: date) -> dict[str, Any]:
        return {
            "account_map": {"Brokerage One": self.BROKERAGE},
            "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
        }

    def _other_side(self, day: date, amount: str) -> str:
        """The checking row of the move, from another file import."""
        with db.get_sessionmaker()() as session:
            category = ledger.ensure_category_path(
                session,
                "expenses.uncategorized" if D(amount) < 0 else "income.uncategorized",
                actor_token_id=None,
            )
            row = ledger.create_flat_transaction(
                session,
                account_ref=self.CHECKING,
                category_ref=str(category.id),
                amount=D(amount),
                date=day,
                description="Transfer to Brokerage One",
                requested_status=core_ledger.Status.POSTED,
                origin=core_ledger.Origin.IMPORT,
                token=None,
                content_hash=f"other-file-{uuid.uuid4().hex}",
            )
            session.commit()
            return str(row.id)

    def _row(self, path: str) -> str:
        """The one row on ``path`` before the cutoff that stands now."""
        with db.get_sessionmaker()() as session:
            (row_id,) = session.execute(
                select(Transaction.id)
                .join(Posting, Posting.transaction_id == Transaction.id)
                .join(Account, Account.id == Posting.account_id)
                .where(
                    Account.path == path,
                    Transaction.status.in_(["pending", "posted"]),
                    Transaction.date < date(_year() + 1, 1, 15),
                    lineage.chain_head_clause(),
                )
            ).scalars()
            return str(row_id)

    def _nightly(self) -> None:
        with db.get_sessionmaker()() as session:
            transfers.auto_link_pass(session)
            session.commit()

    def _again(self, client: TestClient, path: Path, request: dict[str, Any]) -> Decimal:
        """The same request again: what it booked as "Cash before the feed",
        which is what its preview planned; a run after it books nothing."""
        cash = _plan_of(_post(client, PREVIEW, path, request).json(), "Brokerage One")["cash"]
        planned = D(cash["handover"] or 0)
        before = _handover_rows(self.BROKERAGE)
        balance = _cash(self.BROKERAGE, today())
        result = _post(client, IMPORT, path, request)
        assert result.status_code == 200, result.text
        after = _handover_rows(self.BROKERAGE)
        booked = sum((a for _, a in after), D(0)) - sum((a for _, a in before), D(0))
        recorded = result.json()
        # Only ever the handover, never a row of the file's own.
        assert recorded["cash_rows_recorded"] == recorded["handovers_recorded"]
        assert recorded["handovers_recorded"] == len(after) - len(before)
        assert booked == planned
        assert _cash(self.BROKERAGE, today()) == balance + booked
        third = _post(client, IMPORT, path, request).json()
        assert third["handovers_recorded"] == third["cash_rows_recorded"] == 0
        return booked

    @pytest.mark.parametrize("amount", ["12.35", "-12.35"])
    @pytest.mark.parametrize("by_hand", [False, True])
    def test_a_row_linked_with_another_imports_row(
        self, admin_client: TestClient, tmp_path: Path, by_hand: bool, amount: str
    ) -> None:
        path, request, day = self._setup(admin_client, tmp_path, amount)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _cash(self.BROKERAGE, today()) == 0
        file_row = self._row(self.BROKERAGE)
        other = self._other_side(day, str(-D(amount)))
        if by_hand:
            out, into = (other, file_row) if D(amount) > 0 else (file_row, other)
            linked = admin_client.post(
                "/matching/confirm-transfer", json={"outgoing_id": out, "incoming_id": into}
            )
            assert linked.status_code == 200, linked.text
        else:
            self._nightly()
        assert self._row(self.BROKERAGE) == self._row(self.CHECKING)  # one transfer
        assert self._again(admin_client, path, request) == 0
        assert _cash(self.BROKERAGE, day) == D(amount)
        assert _cash(self.BROKERAGE, today()) == 0

    @pytest.mark.parametrize("whole", [False, True])
    def test_one_file_that_holds_both_sides(
        self, admin_client: TestClient, tmp_path: Path, whole: bool
    ) -> None:
        """Both rows in one file, not linked in Quicken, joined by the
        nightly pass: from one request for both halves, and from one each."""
        first_feed = date(_year() + 1, 1, 15)
        day = first_feed - timedelta(days=10)
        self._account(first_feed)
        file = store.InvestmentStore(tmp_path / "both-sides")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        checking = file.add_account("Everyday", "CHECKING")
        file.add_cash(checking, date(_year(), 1, 2), "5000.00", opening=True)
        file.add_cash(checking, day, "-12.35", payee="Transfer to Brokerage One")
        file.add_cash(brokerage, day, "12.35", payee="Example Sweep")
        path = file.close()
        create = {"create": {"type": "checking", "path": self.CHECKING}}
        request = self._request(first_feed)
        if whole:
            request = {
                "account_map": {"Everyday": create, "Brokerage One": self.BROKERAGE},
                "account_options": request["account_options"],
                "investments": {"account_options": request["account_options"]},
            }
            runs = [("/import/quicken", request)]
        else:
            register = {"account_map": {"Everyday": create, "Brokerage One": None}}
            runs = [("/import/quicken", register), (IMPORT, request)]
        for url, body in runs:
            resp = _post(admin_client, url, path, body)
            assert resp.status_code == 200, resp.text
        self._nightly()
        assert _cash(self.BROKERAGE, day) == D("12.35")
        assert _cash(self.BROKERAGE, today()) == 0
        if not whole:
            assert self._again(admin_client, path, request) == 0
            return
        before = _counts()
        preview = _post(admin_client, "/import/quicken/preview", path, request).json()
        cash = _plan_of(preview["investments"], "Brokerage One")["cash"]
        assert cash["handover"] is None
        again = _post(admin_client, "/import/quicken", path, request).json()
        assert again["investments"]["handovers_recorded"] == 0
        assert _counts() == before

    @pytest.mark.parametrize(
        ("acts", "left"),
        [
            (["correct", "link"], "0"),
            (["link", "unlink"], "0"),
            (["link", "unlink", "link"], "0"),
            (["link", "unlink", "correct", "link"], "0"),
            # What the person changed stays changed: the import neither adds
            # the difference back nor takes it out.
            (["amount"], "7.65"),
            (["void"], "-12.35"),
            (["link", "unlink", "amount"], "7.65"),
            (["link", "unlink", "void"], "-12.35"),
            (["link", "unlink", "void", "restore"], "0"),
        ],
        ids="-".join,
    )
    def test_what_a_person_does_to_the_row_books_nothing(
        self, admin_client: TestClient, tmp_path: Path, acts: list[str], left: str
    ) -> None:
        path, request, day = self._setup(admin_client, tmp_path)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        self._other_side(day, "-12.35")
        for act in acts:
            row = self._row(self.BROKERAGE)
            if act == "link":
                body = {"outgoing_id": self._row(self.CHECKING), "incoming_id": row}
                resp = admin_client.post("/matching/confirm-transfer", json=body)
            elif act == "unlink":
                resp = admin_client.post(f"/transactions/{row}/unlink-transfer")
            elif act == "correct":
                resp = admin_client.patch(f"/transactions/{row}", json={"payee": "Example Bank"})
            elif act == "amount":
                resp = admin_client.patch(f"/transactions/{row}", json={"amount": "20.00"})
            else:
                resp = admin_client.post(f"/transactions/{row}/{act}", json={})
            assert resp.status_code == 200, (act, resp.text)
        assert _cash(self.BROKERAGE, today()) == D(left)
        assert self._again(admin_client, path, request) == 0
        assert _cash(self.BROKERAGE, today()) == D(left)

    def test_a_linked_row_is_unlinked_before_it_is_voided(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """So no run ever meets a file row whose transfer a person voided."""
        path, request, day = self._setup(admin_client, tmp_path)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        self._other_side(day, "-12.35")
        self._nightly()
        refused = admin_client.post(f"/transactions/{self._row(self.BROKERAGE)}/void", json={})
        assert refused.status_code == 422, refused.text
        assert "unlink" in refused.text

    @pytest.mark.parametrize("corrected", [False, True])
    @pytest.mark.parametrize("held_by", ["checking row", "other file"])
    def test_a_row_linked_into_a_transfer_the_account_already_had(
        self, admin_client: TestClient, tmp_path: Path, held_by: str, corrected: bool
    ) -> None:
        """The account had the 12.35 before this file: its checking row was
        made a transfer to it, or another file's import wrote the transfer.
        The link voids the file's row as a second record, so the file no
        longer brings that cash, and the next run gives back what the
        handover took out for it. The account ends where it was."""
        path, request, day = self._setup(admin_client, tmp_path)
        if held_by == "checking row":
            row = self._other_side(day, "-12.35")
            made = admin_client.patch(
                f"/transactions/{row}", json={"category": f"[{self.BROKERAGE}]"}
            )
            assert made.status_code == 200, made.text
        else:
            with db.get_sessionmaker()() as session:
                ledger.create_transfer(
                    session,
                    from_account_ref=self.CHECKING,
                    to_account_ref=self.BROKERAGE,
                    amount=D("12.35"),
                    date=day,
                    description="Transfer",
                    requested_status=core_ledger.Status.POSTED,
                    origin=core_ledger.Origin.IMPORT,
                    token=None,
                    content_hash=f"other-file-{uuid.uuid4().hex}",
                )
                session.commit()
        transfer = self._row(self.BROKERAGE)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        ends_at = _cash(self.BROKERAGE, today())
        assert ends_at == (D("12.35") if held_by == "checking row" else 0)
        if corrected:
            with db.get_sessionmaker()() as session:
                file_row = session.execute(
                    select(Transaction)
                    .join(Posting, Posting.transaction_id == Transaction.id)
                    .join(Account, Account.id == Posting.account_id)
                    .where(
                        Account.path == self.BROKERAGE,
                        Transaction.date == day,
                        Transaction.id != uuid.UUID(transfer),
                    )
                ).scalar_one()
                category = ledger.ensure_category_path(
                    session, "income.example_rule", actor_token_id=None
                )
                ledger.recategorize_posted(
                    session, tx=file_row, category_id=category.id, token=None, provenance={}
                )
                session.commit()
        self._nightly()
        assert self._row(self.BROKERAGE) == transfer  # the row went into it
        assert _cash(self.BROKERAGE, today()) == ends_at - D("12.35")
        assert self._again(admin_client, path, request) == D("12.35")
        assert _cash(self.BROKERAGE, today()) == ends_at

    @pytest.mark.parametrize(
        ("by", "corrected"), [("category", False), ("confirm", False), ("confirm", True)]
    )
    def test_a_row_the_account_held_linked_into_the_same_transfer(
        self, admin_client: TestClient, tmp_path: Path, by: str, corrected: bool
    ) -> None:
        """The person had entered the deposit by hand. After the import the
        checking row is linked with that entry, and the nightly pass takes
        the file's row in as well. The transfer is newer than the file's row,
        but the cash in it is what the account held before: the file's row
        was the second record, and the next run gives it back."""
        path, request, day = self._setup(admin_client, tmp_path)
        _hand_row(self.BROKERAGE, day, "12.35")
        held = self._row(self.BROKERAGE)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        assert _cash(self.BROKERAGE, today()) == D("12.35")
        if corrected:  # the entry's current row is now newer than the file's
            fixed = admin_client.patch(f"/transactions/{held}", json={"payee": "Example Bank"})
            assert fixed.status_code == 200, fixed.text
            held = fixed.json()["id"]
        other = self._other_side(day, "-12.35")
        if by == "category":
            body = {"category": f"[{self.BROKERAGE}]"}
            linked = admin_client.patch(f"/transactions/{other}", json=body)
        else:
            body = {"outgoing_id": other, "incoming_id": held}
            linked = admin_client.post("/matching/confirm-transfer", json=body)
        assert linked.status_code == 200, linked.text
        self._nightly()
        assert self._row(self.BROKERAGE) == self._row(self.CHECKING)  # one transfer
        assert _cash(self.BROKERAGE, today()) == 0
        assert self._again(admin_client, path, request) == D("12.35")
        assert _cash(self.BROKERAGE, today()) == D("12.35")

    def test_a_row_entered_after_the_import_linked_into_the_same_transfer(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """The account did not have the cash before the import, so the file
        brought it: the entry made later was the second record."""
        path, request, day = self._setup(admin_client, tmp_path)
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        file_row = self._row(self.BROKERAGE)
        _hand_row(self.BROKERAGE, day, "12.35")
        rows = admin_client.get("/transactions", params={"account": self.BROKERAGE}).json()
        (entry,) = [
            r["id"] for r in rows["items"] if r["date"] == day.isoformat() and r["id"] != file_row
        ]
        body = {"outgoing_id": self._other_side(day, "-12.35"), "incoming_id": entry}
        linked = admin_client.post("/matching/confirm-transfer", json=body)
        assert linked.status_code == 200, linked.text
        self._nightly()
        assert self._row(self.BROKERAGE) == self._row(self.CHECKING)
        assert _cash(self.BROKERAGE, today()) == 0
        assert self._again(admin_client, path, request) == 0
        assert _cash(self.BROKERAGE, today()) == 0

    @pytest.mark.parametrize("held", [False, True])
    def test_a_transfer_whose_pending_side_posts(
        self,
        harness: Harness,
        client: TestClient,
        tmp_path: Path,
        held: bool,
    ) -> None:
        """The other side is a bank's pending row that posts under another
        identity. Linked after the import, the transfer is the file's cash.
        Made a transfer to the brokerage before it (``held``), it is not, and
        posting it moves the file's row on twice: to a clone, then into the
        posted row's transfer."""
        first_feed = today() - timedelta(days=3)
        day = first_feed - timedelta(days=2)
        noon = int(datetime.combine(day, time(12), UTC).timestamp())

        def bank(**row: Any) -> None:
            base = {"amount": "-12.35", "transacted_at": noon}
            harness.use_payload(two_account_payload([{**base, **row}], []))

        bank(id="p1", description="TRANSFER TO BROKERAGE ONE", posted=0, pending=True)
        connection = harness.connect_and_map_both()
        self._account(first_feed)
        path, request = self._file(tmp_path, day), self._request(first_feed)
        params = {"account": "assets.checking", "status": "pending"}
        (pending,) = client.get("/transactions", params=params).json()["items"]
        if held:
            made = client.patch(
                f"/transactions/{pending['id']}", json={"category": f"[{self.BROKERAGE}]"}
            )
            assert made.status_code == 200, made.text
        before = _cash(self.BROKERAGE, today())
        assert _post(client, IMPORT, path, request).status_code == 200
        assert _cash(self.BROKERAGE, today()) == before
        if held:
            self._nightly()
        else:
            with db.get_sessionmaker()() as session:
                (file_row,) = session.execute(
                    select(Transaction.id)
                    .join(Posting, Posting.transaction_id == Transaction.id)
                    .join(Account, Account.id == Posting.account_id)
                    .where(Account.path == self.BROKERAGE, Transaction.date == day)
                ).scalars()
            linked = client.post(
                "/matching/confirm-transfer",
                json={"outgoing_id": pending["id"], "incoming_id": str(file_row)},
            )
            assert linked.status_code == 200, linked.text
        bank(id="z9", description="ACH BROKERAGE ONE 991", posted=noon + 86400)
        harness.sync(connection)
        (posted,) = client.get("/transactions", params={"account": "assets.checking"}).json()[
            "items"
        ]
        assert posted["status"] == "posted" and posted["is_transfer"]
        assert self._again(client, path, request) == (D("12.35") if held else 0)
        assert _cash(self.BROKERAGE, today()) == before

    def _with_an_earlier_versions_row(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, dict[str, Any]]:
        """A second run after the link, as before #1220: 12.35 too much."""
        path, request, day = self._setup(client, tmp_path)
        assert _post(client, IMPORT, path, request).status_code == 200
        self._other_side(day, "-12.35")
        self._nightly()
        with monkeypatch.context() as patch:
            patch.setattr(quicken_investments, "_linked_file_cash", lambda *_: D(0))
            assert _post(client, IMPORT, path, request).status_code == 200
        assert _cash(self.BROKERAGE, today()) == D("12.35")
        return path, request

    def _sync(self, monkeypatch: pytest.MonkeyPatch, days: int, cash: str) -> Decimal | None:
        """The true-up of a sync ``days`` after the cutoff at which the
        broker reports ``cash``: what it booked."""
        day = date(_year() + 1, 1, 15) + timedelta(days=days)
        target = trueup.Target(
            balance_date=day, reported=D(cash), holdings_value=D(0), cash=D(cash)
        )
        with db.get_sessionmaker()() as session, monkeypatch.context() as patch:
            patch.setattr(trueup, "target_cash", lambda *_, **__: target)
            account = session.execute(
                select(Account).where(Account.path == self.BROKERAGE)
            ).scalar_one()
            fetch = RawFetch(
                content_hash=f"sync-{uuid.uuid4().hex}",
                payload_enc=crypto.encrypt("{}"),
                source="quicken",
            )
            session.add(fetch)
            session.flush()
            out = trueup.true_up(
                session, account=account, sf_account={}, raw_fetch=fetch, stale_days=4
            )
            session.commit()
            return out.amount

    def _on(self, days: int) -> Decimal:
        return _cash(self.BROKERAGE, date(_year() + 1, 1, 15) + timedelta(days=days))

    def test_a_run_takes_back_the_row_an_earlier_version_added(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path, request = self._with_an_earlier_versions_row(admin_client, tmp_path, monkeypatch)
        assert self._again(admin_client, path, request) == D("-12.35")
        assert _cash(self.BROKERAGE, today()) == 0

    def test_a_run_takes_it_back_after_a_sync_had_made_up_for_it(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The days before the sync become right; from the sync on the cash
        is off by the row until the next sync."""
        path, request = self._with_an_earlier_versions_row(admin_client, tmp_path, monkeypatch)
        assert self._sync(monkeypatch, 60, "0") == D("-12.35")
        assert [self._on(n) for n in (0, 59, 60, 90)] == [D("12.35"), D("12.35"), 0, 0]
        assert self._again(admin_client, path, request) == D("-12.35")
        assert [self._on(n) for n in (0, 59, 60, 90)] == [0, 0, D("-12.35"), D("-12.35")]
        assert self._sync(monkeypatch, 90, "0") == D("12.35")
        assert [self._on(n) for n in (0, 59, 60, 89, 90)] == [0, 0, D("-12.35"), D("-12.35"), 0]
        assert _cash(self.BROKERAGE, today()) == 0

    def test_a_run_takes_it_back_beside_a_persons_own_offset(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path, request = self._with_an_earlier_versions_row(admin_client, tmp_path, monkeypatch)
        _hand_row(self.BROKERAGE, date(_year() + 1, 1, 16), "-12.35")
        assert _cash(self.BROKERAGE, today()) == 0
        assert self._again(admin_client, path, request) == D("-12.35")
        assert _cash(self.BROKERAGE, today()) == D("-12.35")

    def test_a_sync_between_the_link_and_the_run_that_gives_cash_back(
        self, admin_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The account had the cash before the import. The sync after the
        link makes up for what the link took out, and the run gives it back
        as well: too much until the next sync."""
        path, request, day = self._setup(admin_client, tmp_path)
        row = self._other_side(day, "-12.35")
        made = admin_client.patch(f"/transactions/{row}", json={"category": f"[{self.BROKERAGE}]"})
        assert made.status_code == 200, made.text
        assert _post(admin_client, IMPORT, path, request).status_code == 200
        self._nightly()
        assert _cash(self.BROKERAGE, today()) == 0
        assert self._sync(monkeypatch, 60, "12.35") == D("12.35")
        assert self._again(admin_client, path, request) == D("12.35")
        assert [self._on(n) for n in (0, 59, 60)] == [D("12.35"), D("12.35"), D("24.70")]
        assert self._sync(monkeypatch, 90, "12.35") == D("-12.35")
        assert _cash(self.BROKERAGE, today()) == D("12.35")


class TestOverridesReachInvestmentCash:
    """#894: the request's ``category_overrides`` decide an investment
    account's cash rows, and a row sent to the register whose line is sent
    back pairs with the register half's transfer instead of doubling it."""

    def _file(self, tmp_path: Path) -> Path:
        y = _year()
        file = store.InvestmentStore(tmp_path / "overrides")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        checking = file.add_account("Everyday Checking", "CHECKING")
        deposit = file.add_category("Deposit", store.INCOME)
        bills = file.add_category("Bills", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "5000.00", opening=True)
        file.add_cash(
            brokerage, date(y, 2, 1), "300.00", category=deposit, payee="Example Employer"
        )
        # One move, entered on both sides and never linked by Quicken.
        file.add_cash(checking, date(y, 3, 1), "-500.00", category=bills, payee="Example Sweep")
        file.add_cash(brokerage, date(y, 3, 1), "500.00", category=deposit, payee="Example Sweep")
        return file.close()

    def test_an_override_files_an_investment_row_and_pairs_a_transfer(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self._file(tmp_path)
        request = {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Brokerage One": {"create": {"type": "brokerage"}},
            },
            "category_overrides": [
                {
                    "payee": {"mode": "contains", "text": "example employer"},
                    "category": "income.employer_match",
                },
                {
                    "payee": {"mode": "contains", "text": "example sweep"},
                    "file_account": "Everyday Checking",
                    "category": "[Brokerage One]",
                },
                {
                    "payee": {"mode": "contains", "text": "example sweep"},
                    "file_account": "Brokerage One",
                    "category": "[Everyday Checking]",
                },
            ],
            "investments": {},
        }
        preview = _post(admin_client, "/import/quicken/preview", path, request)
        assert preview.status_code == 200, preview.text
        body = preview.json()
        # An override that matches only investment rows matched something.
        assert 0 not in body["category_overrides_unmatched"]
        assert 2 not in body["category_overrides_unmatched"]
        decided = {o["index"]: o for o in body["investments"]["category_overrides"]}
        assert decided[0]["rows"] == 1 and decided[0]["amount"] == "300.00"
        assert decided[2]["paired"] == 1 and decided[2]["unpaired"] == 0

        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        assert (
            resp.json()["investments"]["category_overrides"]
            == body["investments"]["category_overrides"]
        )
        # The move is one transfer: 500 on the brokerage once, not twice.
        assert _cash("assets.brokerage_one", today()) == D("800.00")
        assert _cash("assets.checking", today()) == D("4500.00")
        with db.get_sessionmaker()() as session:
            employer = session.execute(
                select(func.sum(Posting.amount))
                .join(Account, Account.id == Posting.account_id)
                .where(Account.path == "income.employer_match")
            ).scalar_one()
        assert D(employer) == D("-300.00")
        before = _counts()
        again = dict(request)
        again["account_map"] = {
            "Everyday Checking": "assets.checking",
            "Brokerage One": "assets.brokerage_one",
        }
        assert _post(admin_client, "/import/quicken", path, again).status_code == 200
        assert _counts() == before

    def test_cash_an_override_booked_with_no_file_row_reads_explained(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """#949: a checking line an override sends to the brokerage, which
        the brokerage's own register never recorded, is booked on both sides
        (as documented). The reconciliation names that cash
        (``booked_by_overrides``) instead of leaving it an unexplained
        difference."""
        y = _year()
        file = store.InvestmentStore(tmp_path / "booked")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        checking = file.add_account("Everyday Checking", "CHECKING")
        deposit = file.add_category("Deposit", store.INCOME)
        bills = file.add_category("Bills", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "5000.00", opening=True)
        file.add_cash(
            brokerage, date(y, 2, 1), "300.00", category=deposit, payee="Example Employer"
        )
        file.add_cash(
            checking, date(y, 3, 1), "-600.00", category=bills, payee="Example Contribution"
        )
        path = file.close()
        request = {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Brokerage One": {"create": {"type": "brokerage"}},
            },
            "category_overrides": [
                {
                    "payee": {"mode": "contains", "text": "example contribution"},
                    "file_account": "Everyday Checking",
                    "category": "[Brokerage One]",
                },
            ],
            "investments": {},
        }
        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        assert _cash("assets.brokerage_one", today()) == D("900.00")
        [account] = [
            a
            for a in resp.json()["investments"]["reconciliation"]["accounts"]
            if a["file_accounts"] == ["Brokerage One"]
        ]
        last = account["balances"][-1]
        assert last["file_cash"] == "300.00" and last["purser_cash"] == "900.00"
        assert last["cash_difference"] == "600.00"
        assert last["booked_by_overrides"] == "600.00"
        assert last["cash_unexplained"] == "0.00"
        assert account["cash_reproduced"] is True

    def test_cash_an_override_booked_is_not_subtracted_after_the_feed_took_over(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """#986: on a day outside the cash history of an account whose feed
        keeps its cash true, the handover on the cash cutoff took the file's
        rows out, the override's leg among them, so nothing the override
        booked is in the ledger's cash: ``cash_unexplained`` is
        ``cash_difference`` there, and inside the history it still names it."""
        y = _year()
        file = store.InvestmentStore(tmp_path / "handed")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        checking = file.add_account("Everyday Checking", "CHECKING")
        deposit = file.add_category("Deposit", store.INCOME)
        bills = file.add_category("Bills", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "5000.00", opening=True)
        file.add_cash(
            brokerage, date(y, 2, 1), "300.00", category=deposit, payee="Example Employer"
        )
        file.add_cash(
            checking, date(y, 3, 1), "-600.00", category=bills, payee="Example Contribution"
        )
        path = file.close()
        with db.get_sessionmaker()() as session:
            made = ledger.create_account(
                session,
                name="Brokerage One",
                type_="brokerage",
                path="assets.brokerage_one",
                actor_token_id=None,
            )
            assert made.holdings_source == "feed" and made.balance_true_up
            first_feed = date(y + 1, 1, 15)
            session.add(
                HoldingsSnapshot(
                    account_id=made.id,
                    as_of=first_feed,
                    symbol="EXA",
                    quantity=D("1"),
                    market_value=D("100"),
                )
            )
            session.commit()
        request = {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
                "Brokerage One": "assets.brokerage_one",
            },
            "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
            "category_overrides": [
                {
                    "payee": {"mode": "contains", "text": "example contribution"},
                    "file_account": "Everyday Checking",
                    "category": "[Brokerage One]",
                },
            ],
            "investments": {
                "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
            },
        }
        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        assert resp.json()["investments"]["handovers_recorded"] == 1
        [account] = [
            a
            for a in resp.json()["investments"]["reconciliation"]["accounts"]
            if a["file_accounts"] == ["Brokerage One"]
        ]
        inside = [b for b in account["balances"] if b["in_cash_history"]]
        outside = [b for b in account["balances"] if not b["in_cash_history"]]
        assert inside and outside
        assert inside[-1]["booked_by_overrides"] == "600.00"
        assert inside[-1]["cash_unexplained"] == "0.00"
        for row in outside:
            assert row["booked_by_overrides"] == "0.00"
            assert row["cash_unexplained"] == row["cash_difference"]
        assert account["cash_reproduced"] is True


class TestOverrideWindowAndConditionsOnInvestmentCash:
    """#893 and #892 on the investment half of one request: an investment
    row sent to the register pairs with the register half's transfer within
    the entries' ``within_days`` (nearest date first, then file order, each
    once), and the amount and date conditions decide investment rows and are
    counted as they are for register rows."""

    MAP: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
        "Brokerage One": {"create": {"type": "brokerage"}},
    }

    def _file(self, tmp_path: Path) -> Path:
        y = _year()
        file = store.InvestmentStore(tmp_path / "window")
        brokerage = file.add_account("Brokerage One", "BROKERAGENORMAL")
        checking = file.add_account("Everyday Checking", "CHECKING")
        deposit = file.add_category("Deposit", store.INCOME)
        bills = file.add_category("Bills", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "5000.00", opening=True)
        file.add_cash(
            brokerage, date(y, 2, 1), "300.00", category=deposit, payee="Example Employer"
        )
        file.add_cash(
            brokerage, date(y, 2, 15), "25.00", category=deposit, payee="Example Employer"
        )
        # Checking pays on the 3rd; the brokerage shows a deposit of the same
        # amount on the 1st and on the 4th, never linked by Quicken.
        file.add_cash(checking, date(y, 3, 3), "-500.00", category=bills, payee="Example Sweep")
        file.add_cash(brokerage, date(y, 3, 1), "500.00", category=deposit, payee="Example Sweep")
        file.add_cash(brokerage, date(y, 3, 4), "500.00", category=deposit, payee="Example Sweep")
        return file.close()

    @staticmethod
    def _sweeps(**extra: Any) -> list[dict[str, Any]]:
        return [
            {
                "payee": {"mode": "contains", "text": "example sweep"},
                "file_account": "Everyday Checking",
                "category": "[Brokerage One]",
            },
            {
                "payee": {"mode": "contains", "text": "example sweep"},
                "file_account": "Brokerage One",
                "category": "[Everyday Checking]",
                **extra,
            },
        ]

    def test_the_nearest_row_within_the_window_is_the_transfer_once(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self._file(tmp_path)
        y = _year()
        request = {"account_map": self.MAP, "category_overrides": self._sweeps(), "investments": {}}
        preview = _post(admin_client, "/import/quicken/preview", path, request)
        assert preview.status_code == 200, preview.text
        body = preview.json()
        sent = {o["index"]: o for o in body["investments"]["category_overrides"]}[1]
        assert (sent["paired"], sent["most_days_apart"], sent["within_days"]) == (1, 1, 5)
        assert (sent["unpaired"], sent["unpaired_dates"]) == (1, [date(y, 3, 1).isoformat()])

        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        assert (
            resp.json()["investments"]["category_overrides"]
            == (body["investments"]["category_overrides"])
        )
        # 325 of deposits, the transfer once, and the unpaired 1st's deposit.
        assert _cash("assets.brokerage_one", today()) == D("1325.00")
        assert _cash("assets.checking", today()) == D("4500.00")
        before = _counts()
        again = {
            **request,
            "account_map": {
                "Everyday Checking": "assets.checking",
                "Brokerage One": "assets.brokerage_one",
            },
        }
        assert _post(admin_client, "/import/quicken", path, again).status_code == 200
        assert _counts() == before

    def test_within_days_zero_pairs_only_the_same_day(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self._file(tmp_path)
        request = {
            "account_map": self.MAP,
            "category_overrides": self._sweeps(within_days=0),
            "investments": {},
        }
        preview = _post(admin_client, "/import/quicken/preview", path, request)
        assert preview.status_code == 200, preview.text
        sent = {o["index"]: o for o in preview.json()["investments"]["category_overrides"]}[1]
        assert (sent["paired"], sent["unpaired"], sent["within_days"]) == (0, 2, 0)

    def test_amount_and_dates_decide_investment_rows_and_are_counted(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self._file(tmp_path)
        y = _year()
        employer = {"payee": {"mode": "equals", "text": "Example Employer"}}
        request = {
            "account_map": self.MAP,
            "category_overrides": [
                {**employer, "amount_exact": "300.00", "category": "income.employer_match"},
                {**employer, "effective_from": f"{y + 5}-01-01", "category": "income.later"},
            ],
            "investments": {},
        }
        preview = _post(admin_client, "/import/quicken/preview", path, request)
        assert preview.status_code == 200, preview.text
        body = preview.json()
        decided = {o["index"]: o for o in body["investments"]["category_overrides"]}
        assert (decided[0]["rows"], decided[0]["amount"]) == (1, "300.00")
        assert decided[0]["left_out_by_amount"] == 1
        # The second matched no row anywhere: its detail counts the
        # investment rows its dates left out.
        assert body["category_overrides_unmatched"] == [1]
        (detail,) = body["category_overrides_unmatched_detail"]
        assert detail["left_out_by_dates"] == 2
        assert "among investment cash rows, its dates leave out 2" in detail["hint"]
        resp = _post(admin_client, "/import/quicken", path, request)
        assert resp.status_code == 200, resp.text
        with db.get_sessionmaker()() as session:
            match = session.execute(
                select(func.sum(Posting.amount))
                .join(Account, Account.id == Posting.account_id)
                .where(Account.path == "income.employer_match")
            ).scalar_one()
        assert D(match) == D("-300.00")


class TestWhatTheImportChangesBeyondTheFile:
    """#897, #898, #899: what the preview and the result say about values
    and balances the file's history reaches past its own rows."""

    def test_a_feed_holding_without_a_price_is_valued_from_the_files_closes(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id, first_feed = _fed_account(history)
        with db.get_sessionmaker()() as session:
            session.add(
                HoldingsSnapshot(
                    account_id=uuid.UUID(account_id),
                    as_of=today(),
                    symbol="EXA",
                    quantity=D("28.75"),
                    market_value=D(0),
                )
            )
            session.commit()
        assert _holdings(admin_client, "assets.brokerage_one", today()) == 0
        request = {
            "account_map": {"Brokerage One": "assets.brokerage_one"},
            "account_options": {"Brokerage One": {"cutoff": first_feed.isoformat()}},
        }
        close = history.close_on(history.fund_closes, first_feed - timedelta(days=1))
        assert close is not None
        value = (D("28.75") * close).quantize(D("0.01"))
        expected = [
            {
                "account": "assets.brokerage_one",
                "symbol": "EXA",
                "as_of": today().isoformat(),
                "quantity": "28.7500000000",
                "value_before": None,
                "value_after": str(value),
                "change": str(value),
            }
        ]
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        assert preview["revalued_holdings"] == expected
        result = _post(admin_client, IMPORT, history.path, request).json()
        assert result["revalued_holdings"] == expected
        held = _holdings(admin_client, "assets.brokerage_one", today())
        assert held.quantize(D("0.01")) == value
        assert _post(admin_client, PREVIEW, history.path, request).json()["revalued_holdings"] == []

    def test_a_hand_held_account_with_its_own_later_count_and_cash(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        later = today() - timedelta(days=3)
        resp = admin_client.post(
            f"/accounts/{account_id}/positions",
            json={"symbol": "EXA", "quantity": "42", "as_of": later.isoformat()},
        )
        assert resp.status_code == 201, resp.text
        _hand_row("assets.brokerage_one", today() - timedelta(days=2), "75.00")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one"}}
        plan = _plan_of(_post(admin_client, PREVIEW, history.path, request).json(), "Brokerage One")
        (count,) = plan["later_counts"]
        file_last_on, file_last = history.fund_counts[-1]
        assert count["security"] == FUND and count["symbol"] == "EXA"
        assert count["file_on"] == file_last_on.isoformat()
        assert D(count["file_quantity"]) == file_last
        assert count["purser_on"] == later.isoformat() and D(count["purser_quantity"]) == 42
        last_cash = max(day for day, _a, _w in history.brokerage_cash)
        assert plan["cash"]["carries"] == {
            "as_of": last_cash.isoformat(),
            "file_cash": f"{history.cash_on(history.brokerage_cash, last_cash):.2f}",
            "held_rows": 1,
        }

    def test_the_net_worth_comparison_without_the_accounts_left_out(
        self, admin_client: TestClient, history: History
    ) -> None:
        _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        request = {"account_map": {"Brokerage One": "assets.brokerage_one", "Old Plan": None}}
        result = _post(admin_client, IMPORT, history.path, request).json()
        report = result["reconciliation"]
        assert report["left_out_file_accounts"] == ["Old Plan"]
        year_end = date(history.year, 12, 31)
        row = next(r for r in report["net_worth"] if r["as_of"] == year_end.isoformat())
        outside = history.plan_value(year_end) + history.cash_on(history.plan_cash, year_end)
        assert outside > 0 and D(row["file_left_out"]) == outside.quantize(D("0.01"))
        assert D(row["file_net_worth_without_left_out"]) == D(row["file_net_worth"]) - D(
            row["file_left_out"]
        )
        assert D(row["difference_without_left_out"]) == D(row["purser_net_worth"]) - D(
            row["file_net_worth_without_left_out"]
        )


# A plan's own fund number, as a statement or a feed names a fund the file
# knows by its ticker (#1219). Not all digits: those are #1222's.
FUND_NUMBER = "FUND0412"


class TestTheCutoffJoin:
    """#1219: where a cutoff joins the file's history to the counts Purser
    holds from that day, the preview and the reconciliation note every
    position the file still holds there that Purser has no count of, and
    every count that differs across the join. Notes only: the commit
    writes what it wrote without them."""

    def _cutoff(self, history: History) -> date:
        return date(history.year + 1, 1, 15)

    def _request(self, history: History, symbol: str | None = None) -> dict[str, Any]:
        request: dict[str, Any] = {
            "account_map": {"Brokerage One": "assets.brokerage_one"},
            "account_options": {"Brokerage One": {"cutoff": self._cutoff(history).isoformat()}},
        }
        if symbol is not None:
            request["security_map"] = {FUND: symbol}
        return request

    def _hand_count(
        self, client: TestClient, account_id: str, symbol: str, day: date, q: str
    ) -> None:
        resp = client.post(
            f"/accounts/{account_id}/positions",
            json={"symbol": symbol, "quantity": q, "as_of": day.isoformat()},
        )
        assert resp.status_code == 201, resp.text

    def _file_count(self, history: History) -> Decimal:
        return history.count_on(history.fund_counts, self._cutoff(history) - timedelta(days=1))

    def test_a_fund_held_under_another_symbol_after_the_cutoff(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        cutoff = self._cutoff(history)
        held = self._file_count(history)
        assert held > 0
        self._hand_count(admin_client, account_id, FUND_NUMBER, cutoff, str(held))
        request = self._request(history, "EXFND")
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["security"] == FUND and note["symbol"] == "EXFND"
        assert note["note"] == "no_later_count"
        assert note["file_on"] == (cutoff - timedelta(days=1)).isoformat()
        assert D(note["file_quantity"]) == held
        assert note["purser_on"] is None and note["purser_quantity"] is None
        assert "map it to that symbol in investments.security_map" in note["detail"]
        hint = "if you no longer hold it, end it with a count of 0 on the cutoff day"
        assert hint in note["detail"]
        (joined,) = preview["reconciliation"]["accounts"]
        assert joined["cutoff_notes"] == [note]
        # The commit writes what the preview planned, and its report repeats
        # the notes.
        result = _post(admin_client, IMPORT, history.path, request).json()
        planned = _plan_of(preview, "Brokerage One")["quantities_to_record"]
        assert planned > 0 and result["quantities_recorded"] == planned
        # The file's count carries on beside the fund number.
        later = cutoff + timedelta(days=40)
        resp = admin_client.get(f"/accounts/{account_id}/positions")
        assert {p["symbol"] for p in resp.json()} == {"EXFND", FUND_NUMBER}
        assert _holdings(admin_client, "assets.brokerage_one", later) > 0
        (reported,) = result["reconciliation"]["accounts"]
        assert reported["cutoff_notes"] == [note]
        assert _plan_of(result, "Brokerage One")["cutoff_notes"] == [note]
        # Following the hint clears it: a count of 0 on the cutoff day ends
        # the position there, and no count_differs takes its place.
        (position,) = [
            p
            for p in admin_client.get(f"/accounts/{account_id}/positions").json()
            if p["symbol"] == "EXFND"
        ]
        resp = admin_client.post(
            f"/positions/{position['id']}/events",
            json={"kind": "set_quantity", "occurred_on": cutoff.isoformat(), "quantity": "0"},
        )
        assert resp.status_code == 201, resp.text
        again = _post(admin_client, PREVIEW, history.path, request).json()
        assert _plan_of(again, "Brokerage One")["cutoff_notes"] == []
        assert _plan_of(again, "Brokerage One")["later_counts"] == []
        assert again["reconciliation"]["accounts"][0]["cutoff_notes"] == []

    def test_a_zero_after_the_cutoff_day_is_still_a_step(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        later = self._cutoff(history) + timedelta(days=1)
        self._hand_count(admin_client, account_id, "EXA", later, "0")
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "count_differs" and D(note["purser_quantity"]) == 0
        assert note["purser_on"] == later.isoformat()

    def test_mapped_to_the_symbol_purser_holds_there_is_nothing_to_note(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        held = self._file_count(history)
        self._hand_count(admin_client, account_id, FUND_NUMBER, self._cutoff(history), str(held))
        request = self._request(history, FUND_NUMBER)
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        assert _plan_of(preview, "Brokerage One")["cutoff_notes"] == []
        assert preview["reconciliation"]["accounts"][0]["cutoff_notes"] == []

    def test_a_count_that_steps_at_the_cutoff(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        cutoff = self._cutoff(history)
        self._hand_count(admin_client, account_id, "EXA", cutoff, "16.5")
        request = self._request(history)
        preview = _post(admin_client, PREVIEW, history.path, request).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["symbol"] == "EXA" and note["note"] == "count_differs"
        assert note["file_on"] == (cutoff - timedelta(days=1)).isoformat()
        assert D(note["file_quantity"]) == self._file_count(history)
        assert note["purser_on"] == cutoff.isoformat() and D(note["purser_quantity"]) == D("16.5")
        # The same join is said once, by the cutoff note.
        assert _plan_of(preview, "Brokerage One")["later_counts"] == []
        result = _post(admin_client, IMPORT, history.path, request).json()
        assert result["reconciliation"]["accounts"][0]["cutoff_notes"] == [note]

    def test_a_buy_before_pursers_first_count_continues_from_the_files(
        self, admin_client: TestClient, history: History
    ) -> None:
        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        cutoff = self._cutoff(history)
        resp = admin_client.post(f"/accounts/{account_id}/positions", json={"symbol": "EXA"})
        assert resp.status_code == 201, resp.text
        position = resp.json()["id"]
        held = self._file_count(history)
        events: list[dict[str, str]] = [
            {
                "kind": "buy",
                "occurred_on": (cutoff + timedelta(days=3)).isoformat(),
                "quantity": "2",
                "price": "60.00",
            },
            {
                "kind": "set_quantity",
                "occurred_on": (cutoff + timedelta(days=40)).isoformat(),
                "quantity": str(held + 2),
            },
        ]
        for event in events:
            resp = admin_client.post(f"/positions/{position}/events", json=event)
            assert resp.status_code == 201, resp.text
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        assert _plan_of(preview, "Brokerage One")["cutoff_notes"] == []
        assert _plan_of(preview, "Brokerage One")["later_counts"] == []

    def _feed(self, history: History, rows: list[tuple[str, Decimal | None]]) -> date:
        """``Brokerage One`` as a feed account whose first holdings, on the
        cutoff, are ``rows``."""
        first_feed = self._cutoff(history)
        with db.get_sessionmaker()() as session:
            made = ledger.create_account(
                session,
                name="Brokerage One",
                type_="brokerage",
                path="assets.brokerage_one",
                actor_token_id=None,
            )
            for symbol, quantity in rows:
                session.add(
                    HoldingsSnapshot(
                        account_id=made.id,
                        as_of=first_feed,
                        symbol=symbol,
                        quantity=quantity,
                        market_value=D("1000.00"),
                    )
                )
            session.commit()
        return first_feed

    def test_a_feed_row_without_a_count_is_held_with_nothing_to_compare(
        self, admin_client: TestClient, history: History
    ) -> None:
        self._feed(history, [("EXA", None)])
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        assert _plan_of(preview, "Brokerage One")["cutoff_notes"] == []

    def test_feed_symbols_are_read_as_the_import_reads_a_symbol(
        self, admin_client: TestClient, history: History
    ) -> None:
        self._feed(history, [(" exa ", D("16.5"))])
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "count_differs" and D(note["purser_quantity"]) == D("16.5")

    def test_the_feed_hint_offers_no_cash_line_and_no_unnamed_holding(
        self, admin_client: TestClient, history: History
    ) -> None:
        self._feed(
            history,
            [("CASH", None), ("UNKNOWN", D("5")), ("UNKNOWN #A1B2", D("3")), ("EXB", D("7"))],
        )
        renamed = self._request(history, "EXFND")
        preview = _post(admin_client, PREVIEW, history.path, renamed).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "no_later_count"
        assert "if it is one of EXB there, map it" in note["detail"]
        assert "CASH" not in note["detail"] and "UNKNOWN" not in note["detail"]

    def test_a_feed_that_names_a_fund_by_description_is_not_offered_to_map(
        self, admin_client: TestClient, history: History
    ) -> None:
        self._feed(history, [("EXAMPLE FUND A INDEX", D("28.75"))])
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "no_later_count"
        assert "map it" not in note["detail"]
        assert "EXAMPLE FUND A INDEX by description" in note["detail"]

    def test_a_feed_account_is_compared_with_the_feeds_first_holdings(
        self, admin_client: TestClient, history: History
    ) -> None:
        _account, first_feed = _fed_account(history)
        assert first_feed == self._cutoff(history)
        # The feed's first holdings count 28.75; the file 28.746912.
        preview = _post(admin_client, PREVIEW, history.path, self._request(history)).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "count_differs"
        assert D(note["file_quantity"]) == self._file_count(history) != D("28.75")
        assert note["purser_on"] == first_feed.isoformat()
        assert D(note["purser_quantity"]) == D("28.75")
        # Under a symbol the feed does not hold, the file's count has no
        # count after it.
        renamed = self._request(history, "EXFND")
        preview = _post(admin_client, PREVIEW, history.path, renamed).json()
        (note,) = _plan_of(preview, "Brokerage One")["cutoff_notes"]
        assert note["note"] == "no_later_count" and note["symbol"] == "EXFND"
        assert "if it is one of EXA there, map it" in note["detail"]

    def test_the_command_line_prints_the_notes(
        self, admin_client: TestClient, history: History, tmp_path: Path
    ) -> None:
        from typer.testing import CliRunner

        from purser.cli import app

        account_id = _brokerage(admin_client, "Brokerage One", "assets.brokerage_one")
        self._hand_count(admin_client, account_id, "EXA", self._cutoff(history), "16.5")
        request = self._request(history)
        request_file = tmp_path / "request.json"
        request_file.write_text(
            json.dumps(
                {
                    "account_map": {"Brokerage One": "assets.brokerage_one", "Old Plan": None},
                    "investments": {"account_options": request["account_options"]},
                }
            )
        )
        command = ["import-quicken", str(history.path), "--request", str(request_file)]
        shown = CliRunner().invoke(app, command)
        assert shown.exit_code == 0, shown.output
        assert "at the cutoff: EXA:" in shown.output


# A wallet whose file ticker a listed security also uses (#1017), priced by
# hand in the file: its last close is old, and a provider knows the ticker.
TOKEN = "EXAMPLE TOKEN"
TOKEN_SYMBOL = "EXTOK"
FAKE_PRICE_KEY = "test-key-not-real-0123456789abcdef"


class HandPriced:
    """One wallet account that bought 1000 units of a token two years ago,
    with a close entered by hand in the file on three days."""

    def __init__(self, tmp_path: Path) -> None:
        y = _year()
        self.bought = date(y, 1, 10)
        self.closes = {
            date(y, 1, 10): D("0.40"),
            date(y, 6, 30): D("0.45"),
            date(y + 1, 3, 31): D("0.50"),
        }
        file = store.InvestmentStore(tmp_path / "data")
        wallet = file.add_account("Wallet", "BROKERAGENORMAL")
        token = file.add_security(TOKEN, TOKEN_SYMBOL)
        file.add_action(wallet, token, self.bought, store.BUY, units="1000", amount="-400")
        for day, close in self.closes.items():
            file.add_quote(token, day, str(close))
        self.path = file.close()
        self.request: dict[str, Any] = {"account_map": {"Wallet": "assets.wallet"}}


@pytest.fixture
def hand_priced(admin_client: TestClient, tmp_path: Path) -> HandPriced:
    _brokerage(admin_client, "Wallet", "assets.wallet")
    return HandPriced(tmp_path)


def _token_security(body: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in body["securities"] if s["security"] == TOKEN)


def _stored_closes(symbol: str, source: str) -> dict[date, Decimal]:
    with db.get_sessionmaker()() as session:
        return {
            p.price_date: D(p.close)
            for p in session.execute(
                select(SecurityPrice).where(
                    SecurityPrice.symbol == symbol, SecurityPrice.source == source
                )
            ).scalars()
        }


class TestHandEnteredClosesAreKept:
    """#926: a close a person entered by hand is left alone unless the
    request asks to replace it, and the answer says how many were kept."""

    def test_a_hand_entered_close_is_kept_unless_the_request_replaces_it(
        self, admin_client: TestClient, hand_priced: HandPriced
    ) -> None:
        day = date(hand_priced.bought.year, 6, 30)
        resp = admin_client.post(
            "/prices", json={"symbol": TOKEN_SYMBOL, "date": day.isoformat(), "close": "0.47"}
        )
        assert resp.status_code == 200, resp.text
        preview = _post(admin_client, PREVIEW, hand_priced.path, hand_priced.request).json()
        assert _token_security(preview)["closes"] == {
            "to_record": 2,
            "to_replace": 0,
            "to_keep": 1,
            "already": 0,
        }
        result = _post(admin_client, IMPORT, hand_priced.path, hand_priced.request).json()
        assert (result["closes_recorded"], result["closes_replaced"]) == (2, 0)
        assert result["closes_kept"] == 1
        assert _stored_closes(TOKEN_SYMBOL, "manual")[day] == D("0.47")
        # Valued from the kept close on its date (the read path net worth uses).
        assert _holdings(admin_client, "assets.wallet", day) == D("470.0000")

        request = {**hand_priced.request, "replace_closes": True}
        preview = _post(admin_client, PREVIEW, hand_priced.path, request).json()
        assert _token_security(preview)["closes"] == {
            "to_record": 0,
            "to_replace": 1,
            "to_keep": 0,
            "already": 2,
        }
        again = _post(admin_client, IMPORT, hand_priced.path, request).json()
        assert (again["closes_recorded"], again["closes_replaced"], again["closes_kept"]) == (
            0,
            1,
            0,
        )
        assert _stored_closes(TOKEN_SYMBOL, "manual")[day] == D("0.45")
        assert _holdings(admin_client, "assets.wallet", day) == D("450.0000")


def _price_provider(admin_client: TestClient) -> None:
    resp = admin_client.put(
        "/config", json={"price_provider": "tiingo", "price_api_key": FAKE_PRICE_KEY}
    )
    assert resp.status_code == 200, resp.text


def _listed_provider(asked: list[str]) -> Any:
    """A provider that knows every ticker and answers 0.10 for every day."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path.split("/")[3].upper())
        start = date.fromisoformat(request.url.params["startDate"])
        end = date.fromisoformat(request.url.params["endDate"])
        days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        body = ",".join(f'{{"date": "{d.isoformat()}T00:00:00.000Z", "close": 0.1}}' for d in days)
        return httpx.Response(200, text=f"[{body}]")

    return httpx.Client(transport=httpx.MockTransport(handler))


class TestPricedByHandFromTheImport:
    """#1017: the request can mark a symbol priced by hand before the first
    fetch, so a listed security that shares its ticker never prices it."""

    def test_without_it_a_fetch_prices_the_token_as_the_listed_security(
        self, admin_client: TestClient, hand_priced: HandPriced
    ) -> None:
        _price_provider(admin_client)
        result = _post(admin_client, IMPORT, hand_priced.path, hand_priced.request).json()
        assert result["skip_providers_set"] == []
        asked: list[str] = []
        prices.run_fetch(today=today(), client=_listed_provider(asked))
        networth.consume_watermark()
        assert TOKEN_SYMBOL in asked
        assert _holdings(admin_client, "assets.wallet", today()) == D("100.0000")

    def test_a_symbol_the_request_marks_is_never_asked(
        self, admin_client: TestClient, hand_priced: HandPriced
    ) -> None:
        _price_provider(admin_client)
        request = {**hand_priced.request, "skip_providers": [TOKEN_SYMBOL.lower()]}
        preview = _post(admin_client, PREVIEW, hand_priced.path, request).json()
        assert _token_security(preview)["skip_providers"] is True
        assert _symbol_settings(admin_client) == {}  # a preview writes nothing
        result = _post(admin_client, IMPORT, hand_priced.path, request).json()
        assert result["skip_providers_set"] == [TOKEN_SYMBOL]
        assert _symbol_settings(admin_client) == {TOKEN_SYMBOL: True}
        asked: list[str] = []
        prices.run_fetch(today=today(), client=_listed_provider(asked))
        networth.consume_watermark()
        assert TOKEN_SYMBOL not in asked
        assert _stored_closes(TOKEN_SYMBOL, "tiingo") == {}
        assert _holdings(admin_client, "assets.wallet", today()) == D("500.0000")
        # Already marked: the preview says so, and the import sets nothing.
        preview = _post(admin_client, PREVIEW, hand_priced.path, hand_priced.request).json()
        assert _token_security(preview)["skip_providers"] is True
        again = _post(admin_client, IMPORT, hand_priced.path, request).json()
        assert again["skip_providers_set"] == []

    def test_a_symbol_no_security_of_the_request_is_recorded_under_is_refused(
        self, admin_client: TestClient, hand_priced: HandPriced
    ) -> None:
        request = {**hand_priced.request, "skip_providers": ["OTHER"]}
        before = _counts()
        for url in (PREVIEW, IMPORT):
            resp = _post(admin_client, url, hand_priced.path, request)
            assert resp.status_code == 422, resp.text
            assert "OTHER" in resp.json()["detail"]
        assert _counts() == before
        assert _symbol_settings(admin_client) == {}


def _symbol_settings(client: TestClient) -> dict[str, bool]:
    resp = client.get("/prices/symbols")
    assert resp.status_code == 200, resp.text
    return {row["symbol"]: row["skip_providers"] for row in resp.json()}


def test_the_register_request_carries_both_options(
    admin_client: TestClient, hand_priced: HandPriced
) -> None:
    """The investment half inside the register import's request takes
    ``replace_closes`` and ``skip_providers`` as the investment import does."""
    day = date(hand_priced.bought.year, 6, 30)
    resp = admin_client.post(
        "/prices", json={"symbol": TOKEN_SYMBOL, "date": day.isoformat(), "close": "0.47"}
    )
    assert resp.status_code == 200, resp.text
    request: dict[str, Any] = {
        "account_map": {"Wallet": "assets.wallet"},
        "investments": {"skip_providers": [TOKEN_SYMBOL]},
    }
    preview = _post(admin_client, "/import/quicken/preview", hand_priced.path, request)
    assert preview.status_code == 200, preview.text
    security = _token_security(preview.json()["investments"])
    assert security["skip_providers"] is True and security["closes"]["to_keep"] == 1
    resp = _post(admin_client, "/import/quicken", hand_priced.path, request)
    assert resp.status_code == 200, resp.text
    half = resp.json()["investments"]
    assert half["skip_providers_set"] == [TOKEN_SYMBOL] and half["closes_kept"] == 1
    assert _stored_closes(TOKEN_SYMBOL, "manual")[day] == D("0.47")
    request["investments"]["replace_closes"] = True
    resp = _post(admin_client, "/import/quicken", hand_priced.path, request)
    assert resp.status_code == 200, resp.text
    assert resp.json()["investments"]["closes_replaced"] == 1
    assert _stored_closes(TOKEN_SYMBOL, "manual")[day] == D("0.45")


def test_the_command_line_shows_the_kept_prices_and_the_symbols_priced_by_hand(
    admin_client: TestClient, hand_priced: HandPriced, tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    from purser.cli import app

    day = date(hand_priced.bought.year, 6, 30)
    resp = admin_client.post(
        "/prices", json={"symbol": TOKEN_SYMBOL, "date": day.isoformat(), "close": "0.47"}
    )
    assert resp.status_code == 200, resp.text
    request_file = tmp_path / "request.json"
    request_file.write_text(
        json.dumps(
            {
                "account_map": {"Wallet": "assets.wallet"},
                "investments": {"skip_providers": [TOKEN_SYMBOL]},
            }
        )
    )
    command = ["import-quicken", str(hand_priced.path), "--request", str(request_file)]
    for flags in ([], ["--apply"]):
        shown = CliRunner().invoke(app, [*command, *flags])
        assert shown.exit_code == 0, shown.output
        assert f"{TOKEN_SYMBOL}: 1 prices recorded by hand differ from the file's" in shown.output
        assert f"{TOKEN_SYMBOL}: priced by hand, never asked of a price provider" in shown.output
    assert _symbol_settings(admin_client) == {TOKEN_SYMBOL: True}
