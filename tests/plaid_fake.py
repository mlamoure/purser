"""A fake Plaid for the test suite (#688 slice 1b). No test reaches Plaid.

Responses are synthetic, shaped like what the Sandbox spike recorded
(issue #688, "Plaid Sandbox spike: results"): the same fields, nulls and
numbers with many fractional places, but neutral names (Example Brokerage,
symbols AAAX and BBBX) and made-up ids. Bodies are JSON text with exact
decimal numbers, written from ``Decimal`` values by ``dumps`` so no float
exists anywhere in a fixture.

``FakePlaid`` answers through an ``httpx.MockTransport``, the way the
SimpleFIN client is faked: install it with ``fake.install(monkeypatch)``,
which sets ``purser.feed.plaid.transport_override``.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text, update
from sqlalchemy.orm import Session

import purser.config


@pytest.fixture
def plaid_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Plaid ships switched off (#1030): a test of its routes turns it on
    (``pytestmark = pytest.mark.usefixtures("plaid_enabled")``, with the
    fixture imported into the module)."""
    monkeypatch.setenv("PURSER_PLAID_ENABLED", "true")
    purser.config.get_settings.cache_clear()
    yield
    monkeypatch.delenv("PURSER_PLAID_ENABLED", raising=False)
    purser.config.get_settings.cache_clear()


# Derived, not pasted: nothing here looks like a provider's real key.
CLIENT_ID = "test-client-" + "0" * 12
SECRET = "test-secret-" + "1" * 18
INSTITUTION_ID = "ins_example_1"
INSTITUTION = "Example Brokerage"

# Plaid documents a mask as the last 2 to 4 alphanumeric characters of the
# account number. The standard Item's are ones a digits-only, three-or-more
# name-suffix pattern misses (#961): a letter in one, two digits in the other.
IRA_MASK = "3C45"
K401_MASK = "12"


def dumps(value: Any) -> str:
    """JSON text with every ``Decimal`` written as the exact number it is."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, str)):
        return json.dumps(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))}: {dumps(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(dumps(v) for v in value) + "]"
    raise TypeError(f"not a fixture value: {type(value).__name__}")


def error_body(error_type: str, error_code: str, request_id: str = "req-err") -> dict[str, Any]:
    return {
        "error_type": error_type,
        "error_code": error_code,
        # Plaid's own text may echo request fields: Purser never stores it.
        "error_message": f"echo of the request: access_token={ACCESS_TOKEN_MARK}",
        "display_message": None,
        "documentation_url": "https://plaid.com/docs/errors/",
        "suggested_action": None,
        "request_id": request_id,
    }


ACCESS_TOKEN_MARK = "access-sandbox-test-token-mark"


def item_body(
    item_id: str = "item-example-1",
    *,
    error_code: str | None = None,
    consent_expiration_time: str | None = None,
    last_successful_update: str | None = None,
    institution_id: str = INSTITUTION_ID,
    institution: str = INSTITUTION,
) -> dict[str, Any]:
    return {
        "item": {
            "item_id": item_id,
            "institution_id": institution_id,
            "institution_name": institution,
            "billed_products": ["investments"],
            "consented_products": ["investments", "liabilities", "transactions"],
            "products": ["investments"],
            "error": error_body("ITEM_ERROR", error_code) if error_code else None,
            "consent_expiration_time": consent_expiration_time,
            "update_type": "background",
        },
        "status": {
            "investments": {
                "last_successful_update": last_successful_update,
                "last_failed_update": None,
            },
            "transactions": None,
        },
        "request_id": "req-item",
    }


def security(security_id: str, **fields: Any) -> dict[str, Any]:
    base = {
        "security_id": security_id,
        "name": None,
        "ticker_symbol": None,
        "type": "equity",
        "subtype": None,
        "is_cash_equivalent": False,
        "iso_currency_code": "USD",
        "unofficial_currency_code": None,
        "close_price": None,
    }
    base.update(fields)
    return base


def holding(
    account_id: str, security_id: str, quantity: str, price: str, value: str, **extra: Any
) -> dict[str, Any]:
    base = {
        "account_id": account_id,
        "security_id": security_id,
        "quantity": Decimal(quantity),
        "institution_price": Decimal(price),
        "institution_price_as_of": "2026-11-27",
        "institution_price_datetime": None,
        "institution_value": Decimal(value),
        "cost_basis": None,
        "iso_currency_code": "USD",
        "unofficial_currency_code": None,
        "vested_quantity": None,
        "vested_value": None,
        "tax_lots": [],
    }
    base.update(extra)
    return base


def holdings_body(item_id: str = "item-example-1") -> dict[str, Any]:
    """Two investment accounts and a checking account, after the spike's
    shapes: an IRA whose balance less its holdings equals its currency
    position (it reconciles), and a 401(k) whose currency position differs
    from balance less holdings (it does not)."""
    return {
        "accounts": [
            {
                "account_id": "acct-ira",
                "balances": {
                    "available": None,
                    "current": Decimal("320.76"),
                    "iso_currency_code": "USD",
                    "limit": None,
                    "unofficial_currency_code": None,
                    "last_updated_datetime": None,
                },
                "mask": IRA_MASK,
                "name": "Example IRA",
                "official_name": None,
                "type": "investment",
                "subtype": "ira",
            },
            {
                "account_id": "acct-401k",
                "balances": {
                    "available": None,
                    "current": Decimal("23631.9805"),
                    "iso_currency_code": "USD",
                    "limit": None,
                    "unofficial_currency_code": None,
                    "last_updated_datetime": None,
                },
                "mask": K401_MASK,
                "name": "Example 401k",
                "official_name": None,
                "type": "investment",
                "subtype": "401k",
            },
            {
                "account_id": "acct-checking",
                "balances": {
                    "available": Decimal("100"),
                    "current": Decimal("110"),
                    "iso_currency_code": "USD",
                    "limit": None,
                    "unofficial_currency_code": None,
                    "last_updated_datetime": None,
                },
                "mask": "0000",
                "name": "Example Checking",
                "official_name": None,
                "type": "depository",
                "subtype": "checking",
            },
        ],
        "holdings": [
            holding("acct-ira", "sec-aaax", "3.000000005", "106.91666", "320.75"),
            holding("acct-ira", "sec-usd", "0.01", "1", "0.01"),
            holding(
                "acct-401k",
                "sec-bbbx",
                "121.123456789",
                "100.5",
                "12173.07738",
                cost_basis=Decimal("11000.5"),
            ),
            holding("acct-401k", "sec-mmf", "606.8858", "1", "606.8858"),
            holding("acct-401k", "sec-usd", "12345.67", "1", "12345.67"),
        ],
        "securities": [
            security("sec-aaax", name="Example Equity Fund", ticker_symbol="AAAX", type="etf"),
            security(
                "sec-bbbx", name="Example Bond Fund", ticker_symbol="BBBX", type="mutual fund"
            ),
            security(
                "sec-mmf",
                name="Example Money Market",
                ticker_symbol="MMFX",
                type="mutual fund",
                subtype="money market fund",
                is_cash_equivalent=True,
            ),
            security("sec-usd", name="U S Dollar", type="cash", is_cash_equivalent=True),
            # An unheld catalog entry: the catalog changes between calls.
            security("sec-unheld", name="Example Other", ticker_symbol="OTHX"),
        ],
        "item": {
            "item_id": item_id,
            "institution_id": INSTITUTION_ID,
            "institution_name": INSTITUTION,
        },
        "request_id": "req-holdings",
    }


# Investment accounts with awkward masks, for the privacy canaries (#961):
# (account id, name, mask). Two digits, a letter, empty, very long, and two
# accounts sharing one name (told apart only by their masks). Each name is
# distinctive, so a canary can look for it next to its mask in any form
# ("Canary Rollover (47)", "assets.canary_rollover_47").
AWKWARD_ACCOUNTS = (
    ("acct-canary-mask-two-digits", "Canary Rollover", "47"),
    ("acct-canary-mask-letter", "Canary Roth", "3C45"),
    ("acct-canary-mask-empty", "Canary Pension", ""),
    ("acct-canary-mask-long", "Canary Trust", "Q7ZK9M2XWL4R8VNT"),
    ("acct-canary-mask-same-a", "Canary Brokerage", "9Z"),
    ("acct-canary-mask-same-b", "Canary Brokerage", "K7"),
)


def awkward_holdings_body(item_id: str = "item-example-1") -> dict[str, Any]:
    """``holdings_body`` with the awkward-mask accounts added (no holdings,
    each with its own balance)."""
    body = holdings_body(item_id)
    for n, (account_id, name, mask) in enumerate(AWKWARD_ACCOUNTS, start=1):
        body["accounts"].append(
            {
                "account_id": account_id,
                "balances": {
                    "available": None,
                    "current": Decimal(f"{1000 + n * 111}.25"),
                    "iso_currency_code": "USD",
                    "limit": None,
                    "unofficial_currency_code": None,
                    "last_updated_datetime": None,
                },
                "mask": mask,
                "name": name,
                "official_name": None,
                "type": "investment",
                "subtype": "brokerage",
            }
        )
    return body


def mask_leaks(text: str, *, item_id: str | None = None, ids: bool = True) -> list[str]:
    """What of the awkward-mask accounts ``text`` gives away (#961): a mask
    of four or more characters anywhere, any mask next to its account's name
    in any spelling (a name suffix, a ledger path), a ``mask`` key with a
    value, a Plaid account id (unless ``ids`` is False: an audit row names
    the feed account it maps), or the Item id."""
    import re

    found = []
    flat = re.sub(r"[^a-z0-9]+", "_", text.lower())
    accounts = (
        *AWKWARD_ACCOUNTS,
        ("acct-ira", "Example IRA", IRA_MASK),
        ("acct-401k", "Example 401k", K401_MASK),
    )
    for account_id, name, mask in accounts:
        if ids and account_id in text:
            found.append(account_id)
        if not mask:
            continue
        if len(mask) >= 4 and mask in text:
            found.append(mask)
        label = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if f"{label}_{mask.lower()}" in flat:
            found.append(f"{name} next to {mask}")
    if re.search(r'"(x-)?mask"\s*:\s*"[^"]', text):
        found.append("a mask key")
    if item_id and item_id in text:
        found.append(item_id)
    return found


def link_token_get(
    *,
    finished: bool = True,
    public_token: str | None = "public-sandbox-test-mark",
    exit_status: str | None = None,
    accounts: list[dict[str, Any]] | None = None,
    institution_id: str = INSTITUTION_ID,
    institution: str = INSTITUTION,
) -> dict[str, Any]:
    # Finished a moment ago: the public token is good for 30 minutes from it.
    finished_at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    session: dict[str, Any] = {
        "link_session_id": "ls-1",
        "started_at": "2026-11-29T12:00:00Z",
        "finished_at": finished_at if finished else None,
        "events": [
            {
                "event_name": "HANDOFF" if public_token else "EXIT",
                "timestamp": "2026-11-29T12:03:00Z",
                "event_id": "ev-1",
                "event_metadata": {
                    "institution_id": institution_id,
                    "institution_name": institution,
                },
            }
        ],
        "results": None,
        "exit": None,
    }
    if finished and public_token:
        session["results"] = {
            "item_add_results": [
                {
                    "public_token": public_token,
                    "accounts": accounts
                    if accounts is not None
                    else [
                        {
                            "id": "acct-ira",
                            "name": "Example IRA",
                            "mask": IRA_MASK,
                            "type": "investment",
                            "subtype": "ira",
                        },
                        {
                            "id": "acct-401k",
                            "name": "Example 401k",
                            "mask": K401_MASK,
                            "type": "investment",
                            "subtype": "401k",
                        },
                    ],
                    "institution": {"institution_id": institution_id, "name": institution},
                }
            ]
        }
    elif finished:
        session["exit"] = {
            "error": None,
            "metadata": {
                "institution": {"institution_id": institution_id, "name": institution},
                "status": exit_status or "requires_credentials",
                "link_session_id": "ls-1",
                "request_id": "req-exit",
            },
        }
    return {
        "link_token": "link-sandbox-test-mark",
        "created_at": "2026-11-29T12:00:00Z",
        "expiration": "2026-11-29T12:30:00Z",
        "link_sessions": [session] if finished else [],
        "request_id": "req-ltg",
    }


def inv_tx(
    tx_id: str,
    account_id: str = "acct-ira",
    *,
    on: date,
    type_: str | None,
    subtype: str | None = None,
    amount: str | None = None,
    quantity: str | None = "0",
    price: str | None = "0",
    fees: str | None = "0",
    security_id: str | None = None,
    name: str | None = None,
    at: str | None = None,
    cancels: str | None = None,
    currency: str | None = "USD",
) -> dict[str, Any]:
    """One investment transaction as Plaid sends it (the spike's fields):
    ``amount`` positive when money leaves the account."""
    return {
        "account_id": account_id,
        "investment_transaction_id": tx_id,
        "security_id": security_id,
        "date": on.isoformat(),
        "transaction_datetime": at,
        "name": name,
        "quantity": None if quantity is None else Decimal(quantity),
        "amount": None if amount is None else Decimal(amount),
        "price": None if price is None else Decimal(price),
        "fees": None if fees is None else Decimal(fees),
        "type": type_,
        "subtype": subtype,
        "iso_currency_code": currency,
        "unofficial_currency_code": None,
        "cancel_transaction_id": cancels,
    }


def ira_history(today: date) -> list[dict[str, Any]]:
    """The IRA's history, every row well before ``today``: a contribution, a
    buy of AAAX with a separately stated fee (the amount is quantity times
    price, the fee not in it), a dividend, an account fee that carries a
    quantity (a cash row: no shares move) and a buy-and-cancel pair."""
    d = today - timedelta(days=1)
    return [
        inv_tx(
            "itx-contrib",
            on=d - timedelta(days=400),
            type_="cash",
            subtype="contribution",
            amount="-500",
            quantity="-500",
            price="1",
            name="CONTRIBUTION",
        ),
        inv_tx(
            "itx-buy",
            on=d - timedelta(days=300),
            type_="buy",
            subtype="buy",
            amount="300",
            quantity="3.000000005",
            price="100",
            fees="2",
            security_id="sec-aaax",
            name="BUY AAAX",
            at=(d - timedelta(days=302)).isoformat() + "T14:00:00Z",
        ),
        inv_tx(
            "itx-div",
            on=d - timedelta(days=200),
            type_="cash",
            subtype="dividend",
            amount="-8.72",
            security_id="sec-aaax",
            name="DIVIDEND AAAX",
        ),
        inv_tx(
            "itx-fee",
            on=d - timedelta(days=100),
            type_="fee",
            subtype="account fee",
            amount="3",
            quantity="3",
            price="1",
            name="ACCOUNT FEE",
        ),
    ]


def history_body(
    rows: list[dict[str, Any]], *, offset: int = 0, count: int = 500, total: int | None = None
) -> dict[str, Any]:
    page = rows[offset : offset + count]
    return {
        "accounts": holdings_body()["accounts"],
        "investment_transactions": page,
        "securities": holdings_body()["securities"],
        "total_investment_transactions": len(rows) if total is None else total,
        "item": {"item_id": "item-example-1", "institution_id": INSTITUTION_ID},
        "request_id": f"req-hist-{offset}",
    }


Handler = Callable[[dict[str, Any]], tuple[int, Any]]


@dataclass
class FakePlaid:
    """Answers by endpoint. ``routes`` maps an endpoint to a handler taking
    the request body and returning ``(status, body)``; ``calls`` records
    every request (endpoint, headers, body) for assertions."""

    routes: dict[str, Handler] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, str], dict[str, Any]]] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)

    def answer(self, endpoint: str, body: Any, status: int = 200) -> None:
        self.routes[endpoint] = lambda _request: (status, body)

    def history(self, rows: list[dict[str, Any]], *, total: int | None = None) -> "FakePlaid":
        """Answer ``/investments/transactions/get`` with ``rows``, paged by
        the request's ``options.offset`` and ``options.count`` and limited to
        its window, as Plaid does."""

        def handler(request: dict[str, Any]) -> tuple[int, Any]:
            options = request.get("options") or {}
            start, end = request.get("start_date"), request.get("end_date")
            inside = [r for r in rows if start <= r["date"] <= end]
            return 200, history_body(
                inside,
                offset=int(options.get("offset", 0)),
                count=int(options.get("count", 100)),
                total=total,
            )

        self.routes["/investments/transactions/get"] = handler
        return self

    def not_ready(self) -> "FakePlaid":
        """History still being gathered: PRODUCT_NOT_READY."""
        self.answer(
            "/investments/transactions/get",
            error_body("ITEM_ERROR", "PRODUCT_NOT_READY"),
            status=400,
        )
        return self

    def count(self, endpoint: str) -> int:
        return sum(1 for e, _h, _b in self.calls if e == endpoint)

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            endpoint = request.url.path
            body = json.loads(request.content or b"{}")
            self.calls.append((endpoint, dict(request.headers), body))
            self.hosts.append(f"{request.url.scheme}://{request.url.host}")
            route = self.routes.get(endpoint)
            if route is None:
                return httpx.Response(
                    400, text=dumps(error_body("INVALID_REQUEST", "UNKNOWN_FIELDS"))
                )
            status, answer = route(body)
            text = answer if isinstance(answer, str) else dumps(answer)
            return httpx.Response(status, text=text)

        return httpx.MockTransport(handler)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakePlaid":
        from purser.feed import plaid

        monkeypatch.setattr(plaid, "transport_override", self.transport())
        return self

    def standard(self, *, item_id: str = "item-example-1", awkward: bool = False) -> "FakePlaid":
        """A healthy Item: link creation, a finished session, the exchange,
        ``/item/get`` and holdings."""
        expiration = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
        self.answer(
            "/link/token/create",
            {
                "link_token": "link-sandbox-test-mark",
                "expiration": expiration,
                "hosted_link_url": "https://secure.plaid.com/hl/test-mark",
                "request_id": "req-ltc",
            },
        )
        self.answer("/link/token/get", link_token_get())
        self.answer(
            "/item/public_token/exchange",
            {"access_token": ACCESS_TOKEN_MARK, "item_id": item_id, "request_id": "req-x"},
        )
        self.answer("/item/get", item_body(item_id))
        self.answer(
            "/investments/holdings/get",
            awkward_holdings_body(item_id) if awkward else holdings_body(item_id),
        )
        self.answer("/item/remove", {"request_id": "req-rm"})
        self.answer(
            "/item/access_token/invalidate",
            {"new_access_token": ACCESS_TOKEN_MARK + "-rotated", "request_id": "req-rot"},
        )
        self.answer("/institutions/get", {"institutions": [], "total": 1, "request_id": "req-i"})
        self.history([])  # holdings only: no investment transactions yet
        return self


def bundle(
    *calls: tuple[str, int, Any],
    fetched_at: str = "2026-11-29T12:00:00+00:00",
    environment: str = "sandbox",
) -> dict[str, Any]:
    """An archived Plaid bundle from ``(endpoint, status, body)`` triples."""
    return {
        "provider": "plaid",
        "schema": 1,
        "environment": environment,
        "fetched_at": fetched_at,
        "calls": [
            {
                "endpoint": endpoint,
                "params": {},
                "status": status,
                "body": body if isinstance(body, str) else dumps(body),
            }
            for endpoint, status, body in calls
        ],
    }


def clear_plaid(session: Session) -> None:
    """Connections survive reset_db (raw_fetches holds them): put the Plaid
    links earlier tests left out of the way. Their ``plaid_items`` rows go,
    so this test's counts are its own; the connections stay, disabled."""
    from purser.models import Connection

    session.execute(text("DELETE FROM plaid_items"))
    session.execute(
        update(Connection).where(Connection.provider == "plaid").values(status="disabled")
    )
    session.commit()


def seed_awkward_link(session: Session, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """A Plaid link whose Item holds the awkward-mask accounts, synced once
    through this fake (installed for the rest of the test), for the privacy
    canaries (#961). Returns the connection id and the Item id; undo it with
    ``clear_plaid`` (connections outlive ``reset_db``)."""
    import uuid

    from purser import appsettings
    from purser.feed import plaid_link, service

    item_id = f"item-canary-{uuid.uuid4().hex[:12]}"
    FakePlaid().standard(item_id=item_id, awkward=True).install(monkeypatch)
    clear_plaid(session)
    plaid_link.set_keys(
        session, client_id=CLIENT_ID, secret=SECRET, environment="sandbox", actor_token_id=None
    )
    session.commit()
    appsettings.invalidate()
    connection = plaid_link._create_connection(
        session,
        access_token=ACCESS_TOKEN_MARK,
        item_id=item_id,
        institution_id=INSTITUTION_ID,
        institution_name=INSTITUTION,
        environment="sandbox",
        actor_token_id=None,
    )
    session.commit()
    service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
    session.commit()
    return connection.id, item_id
