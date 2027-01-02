# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Agent-requested privacy on the REST API (issue #613).

The same seeded ledger as tests/test_privacy.py (distinctive payees,
descriptions, schedule names, rule text and single amounts). Every REST read
route must declare what it emits; every declared route that can withhold is
called as an API token with ``withhold=payee,description,amount`` and must
not return a seeded value. A request without ``withhold`` gets full detail.
Payee references work as inputs, ``POST /transactions/present`` links rows
for the signed-in person, and the audit row records the request's privacy.
"""

import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import routing
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

from purser import crypto
from purser.admin.auth import require_admin, require_admin_session, require_read
from purser.api.disclosure import EMITS_ATTR
from purser.core.ledger import normalize_payee
from purser.investments import tax
from tests import bank_text, plaid_fake
from tests.conftest import now, today
from tests.plaid_fake import plaid_enabled  # noqa: F401 (fixture)
from tests.test_privacy import (  # noqa: F401 (fixture re-export)
    BACKING_AMOUNTS,
    BACKING_PAYEES,
    BACKING_TEXTS,
    BUDGET_LINE_TARGET,
    BUDGET_OVER_ROW,
    DESCRIPTIONS,
    PAYEES,
    PLAID_AMOUNTS,
    PLAID_IDS,
    PLAID_ITEM,
    PLAID_TEXTS,
    RULE_TEXT,
    SCHEDULE_NAMES,
    SCHEDULE_PAYEES,
    SINGLE_AMOUNTS,
    _amount_at,
    assert_history_withheld,
    assert_quoted_amount_withheld,
    budget_over,
    history_row,
    plaid_history,
    quoting,
    seeded,
    split_backing_seed,
)
from tests.test_suggestions import _month_day

ALL = "payee,description,amount"
LOAN_RATE_NOTE = "CANARY-LOAN-RATE-NOTE"
LOAN_RATE_PAYMENT = "269.3791"
# A credit limit under what the seeded card owes, so its chart is over it.
CARD_LIMIT = "13.5791"
# Admin, sign-in and instance routes: not ledger data an integration reads.
EXEMPT_PREFIXES = ("/auth", "/users", "/tokens", "/audit", "/config", "/clock", "/oauth")
EXEMPT_PATHS = {
    "/llms.txt",
    "/source",
    "/healthz",
    "/.well-known/oauth-authorization-server",
}
READ_POSTS = {
    "/import/qif/preview",
    "/import/csv/preview",
    "/import/quicken/investments/preview",
    "/import/quicken/preview",
    "/transactions/present",
    # A selection's count and totals (#1590): aggregates only.
    "/transactions/selection/totals",
    # What a schedule's criteria would match (#1622): the form is the body.
    "/schedules/match-preview",
    # The payments a schedule form would plan (#1900): the form is the body.
    "/schedules/next-payments",
    # What if I sell (#1347): a read with a body, the lots named.
    "/positions/{position_id}/sell-estimate",
}


# The real route set is about 55 read routes; a walk that finds far fewer has
# stopped seeing the included routers (as the APIRoute-only walk did under
# FastAPI 0.162, #648 M3) and would pass every check below vacuously.
MIN_READ_ROUTES = 40


def _declared(route: Any) -> Any:
    for dep in route.dependant.dependencies:
        emits = getattr(dep.call, EMITS_ATTR, None)
        if emits is not None:
            return emits
    return None


def _all_routes(client: TestClient) -> list[Any]:
    """Every HTTP route the app serves, with its effective path and
    dependencies. FastAPI 0.162 keeps an included router as one
    ``_IncludedRouter`` entry in ``app.routes``; ``iter_route_contexts``
    (what FastAPI's own OpenAPI generation walks) unwraps it at any depth."""
    return [
        ctx
        for ctx in routing.iter_route_contexts(client.app.routes)  # type: ignore[attr-defined]
        if ctx.methods and getattr(ctx, "dependant", None) is not None
    ]


def _read_routes(client: TestClient) -> list[Any]:
    out = []
    for route in _all_routes(client):
        if not route.include_in_schema:
            continue
        if route.path in EXEMPT_PATHS or route.path.startswith(EXEMPT_PREFIXES):
            continue
        if "GET" in route.methods or (route.path in READ_POSTS and "POST" in route.methods):
            out.append(route)
    return out


def _response_schema(spec: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    """The JSON schema of a route's success response in the OpenAPI document."""
    responses = spec["paths"][path][method]["responses"]
    ok = next(body for code, body in sorted(responses.items()) if code.startswith("2"))
    return dict(ok.get("content", {}).get("application/json", {}).get("schema", {}))


def _steps(path: str) -> list[str]:
    """A declared path as schema steps: ``items[].amount`` -> items, [], amount."""
    out: list[str] = []
    for part in path.split("."):
        out += [part[:-2], "[]"] if part.endswith("[]") and part != "[]" else [part]
    return out


def _alternatives(spec: dict[str, Any], schema: dict[str, Any]) -> list[dict[str, Any]]:
    while "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return [alt for part in schema[key] for alt in _alternatives(spec, part)]
    return [schema]


def _schema_has(spec: dict[str, Any], schema: dict[str, Any], steps: list[str]) -> bool:
    """Whether ``steps`` lead to a field of the response schema. A free-form
    object (a ``dict`` with no declared properties) may hold any key, so a
    path into one is taken on trust: the canary's seeded values check it."""
    if not steps:
        return True
    head, rest = steps[0], steps[1:]
    for alt in _alternatives(spec, schema):
        if head == "[]":
            if alt.get("type") == "array" and _schema_has(spec, alt.get("items", {}), rest):
                return True
            continue
        properties = alt.get("properties") or {}
        if head in properties:
            if _schema_has(spec, properties[head], rest):
                return True
            continue
        extra = alt.get("additionalProperties", not properties)
        free_form = alt.get("type", "object") == "object" and not properties and extra
        if free_form and (not isinstance(extra, dict) or _schema_has(spec, extra, rest)):
            return True
    return False


DECIMAL = re.compile(r"^-?\d+(\.\d+)?$")


def _decimals(value: Any, path: str) -> list[tuple[str, str]]:
    """Every string leaf of ``value`` that is a decimal number, by its
    declaration path (``[].payload.pairs[].was``)."""
    if isinstance(value, dict):
        return [found for k, v in value.items() for found in _decimals(v, f"{path}.{k}")]
    if isinstance(value, list):
        return [found for v in value for found in _decimals(v, f"{path}[]")]
    if isinstance(value, str) and DECIMAL.match(value):
        return [(path, value)]
    return []


def _bearer(seeded: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {seeded['token']}"}


def _leaks(
    path: str,
    body: str,
    extra_texts: tuple[str, ...] = (),
    extra_amounts: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    found = []
    for secret in PAYEES + SCHEDULE_PAYEES + SCHEDULE_NAMES + DESCRIPTIONS + [RULE_TEXT]:
        if secret in body:
            found.append((path, secret))
    for secret in extra_texts:
        if secret in body:
            found.append((path, secret))
    for amount in (*SINGLE_AMOUNTS, *extra_amounts):
        i = _amount_at(body, amount)
        if i >= 0:
            found.append((path, body[max(0, i - 100) : i + 20]))
    return found


def _plaid_leaks(
    path: str, body: str, extra_texts: tuple[str, ...], extra_amounts: tuple[str, ...]
) -> list[tuple[str, str]]:
    """``_leaks`` for the Plaid seed's own values only (the canary's ledger
    values are checked by the withheld walk)."""
    found = [(path, secret) for secret in extra_texts if secret in body]
    for amount in extra_amounts:
        i = _amount_at(body, amount)
        if i >= 0:
            found.append((path, body[max(0, i - 100) : i + 20]))
    return found


# Evidence-bearing suggestions (#648 M2): only GET /suggestions/{id} returns
# a card's full evidence, and the seed's one card (an agent proposal) has
# none. A detected schedule's evidence carries each occurrence's amount and
# statistics of them; a match card's carries the bank row's own text.
EVIDENCE_PAYEE = "Tessellate Insurance"
EVIDENCE_AMOUNTS = ("-74.13", "-76.58", "-79.02", "-81.47")
# Two bills the matcher proposes against bank rows (expected, posted, the
# variance between them): two, so the forecast's net of pending matches (an
# aggregate) is no one bill's amount.
MATCH_PAIRS = (
    # Both schedules can claim both rows. Exercise the other card's disclosure
    # as well as the list, including either assignment the matcher might pick.
    ("Halcyon Utilities", "Halcyon Utilities Water", "-188.41", "-97.36", "91.05"),
    ("Halcyon Utilities", "Halcyon Utilities Gas", "-143.27", "-66.52", "76.75"),
)
MATCH_PAYEES = tuple(name for pair in MATCH_PAIRS for name in pair[:2])
MATCH_AMOUNTS = (*tuple(amount for pair in MATCH_PAIRS for amount in pair[2:]), "121.89", "45.91")
MATCH_BANK_TEXT = "CANARY-EVID-BANKTEXT"
# A schedule whose auto-confirm rule settles its bank row (#705): what
# "Confirmed automatically" lists — the scheduled and posted amounts, the
# difference, the payee and the bank's text.
RULE_PAYEE = "Quillmoor Electric"
RULE_AMOUNTS = ("-152.38", "-163.91", "-11.53")
RULE_BANK_TEXT = "CANARY-RULE-BANKTEXT"
EVIDENCE_TEXTS = (EVIDENCE_PAYEE, *MATCH_PAYEES, MATCH_BANK_TEXT, RULE_PAYEE, RULE_BANK_TEXT)


def _bank_row(
    engine: Engine,
    *,
    payee: str,
    amount: str,
    on: Any,
    description: str,
    content_hash: str | None = None,
    account_path: str = "assets.checking",
) -> Any:
    """An import-origin row on ``account_path`` (checking), as the importer
    writes one; its id."""
    with engine.begin() as conn:
        account = conn.execute(
            text("SELECT id FROM accounts WHERE path = :p"), {"p": account_path}
        ).scalar_one()
        category = conn.execute(
            text("SELECT id FROM accounts WHERE path = 'expenses.groceries'")
        ).scalar_one()
        payee_id = (
            conn.execute(
                text("SELECT id FROM payees WHERE name_bidx = :b"),
                {"b": crypto.blind_index(normalize_payee(payee))},
            ).scalar_one_or_none()
            or conn.execute(
                text("INSERT INTO payees (name_enc, name_bidx) VALUES (:n, :b) RETURNING id"),
                {"n": crypto.encrypt(payee), "b": crypto.blind_index(normalize_payee(payee))},
            ).scalar_one()
        )
        tx = conn.execute(
            text(
                "INSERT INTO transactions"
                " (date, payee_id, description_enc, status, origin, content_hash)"
                " VALUES (:d, :p, :desc, 'posted', 'import', :h) RETURNING id"
            ),
            {"d": on, "p": payee_id, "desc": crypto.encrypt(description), "h": content_hash},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO postings (transaction_id, account_id, amount) VALUES"
                " (:tx, :account, :amount), (:tx, :category, :negated)"
            ),
            {
                "tx": tx,
                "account": account,
                "category": category,
                "amount": amount,
                "negated": str(-Decimal(amount)),
            },
        )
    return tx


@pytest.fixture
def evidence_cards(
    seeded: dict[str, Any], admin_client: TestClient, migrated_engine: Engine
) -> dict[str, str]:
    """A detected schedule card and a match card, by kind."""
    for months_ago, amount in zip((3, 2, 1, 0), EVIDENCE_AMOUNTS, strict=True):
        _bank_row(
            migrated_engine,
            payee=EVIDENCE_PAYEE,
            amount=amount,
            on=_month_day(months_ago, 15),
            description=f"{EVIDENCE_PAYEE.upper()} PREMIUM",
        )
    r = admin_client.post("/schedules/detect")
    assert r.status_code == 200, r.text
    # Bills and bank rows the matcher proposes but does not auto-match:
    # close payee and date, far-off amount. One-time scheduled bills: a row
    # no schedule made matches by exact amount only (decision 222).
    for i, (bill_payee, bank_payee, expected, posted, _) in enumerate(MATCH_PAIRS):
        r = admin_client.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "category": "expenses.groceries",
                "once": True,
                "dtstart": today().isoformat(),
                "amount": expected,
                "payee": bill_payee,
            },
        )
        assert r.status_code == 201, r.text
        _bank_row(
            migrated_engine,
            payee=bank_payee,
            amount=posted,
            on=today() + timedelta(days=3),
            description=f"{MATCH_BANK_TEXT}-{i}",
        )
    r = admin_client.post(
        "/schedules",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount_type": "estimated",
            "estimate_basis": "last",
            "amount": RULE_AMOUNTS[0],
            "payee": RULE_PAYEE,
            "amount_match": "any",
        },
    )
    assert r.status_code == 201, r.text
    _bank_row(
        migrated_engine,
        payee=RULE_PAYEE,
        amount=RULE_AMOUNTS[1],
        on=today() + timedelta(days=1),
        description=RULE_BANK_TEXT,
    )
    r = admin_client.post("/matching/run")
    assert r.status_code == 200, r.text
    assert r.json()["rule_confirmed"] == 1, r.json()
    cards: dict[str, str] = {}
    for card in admin_client.get("/suggestions", params={"status": "all"}).json():
        detail = admin_client.get(f"/suggestions/{card['id']}").json()
        if (detail.get("evidence") or {}).get("occurrences"):
            cards.setdefault(card["kind"], card["id"])
    assert {"schedule", "match"} <= set(cards), cards
    return cards


# A bank that re-sent a posted row with its sign flipped (#638): the
# feed.sign_changed event's pairs carry what the bank sent before and now,
# one row's amount each (``was``, ``now``), and the sign_change card keeps
# them too. The original is Marrowfield's and the groceries' next row, so no
# total is its own amount.
SIGN_PAYEE = "Marrowfield Grocer"
# A transfer partner farther apart than the window (#798): the card row the
# register offers to link by hand.
PARTNER_AMOUNT = "71.17"
PARTNER_PAYEE = "Quillmere Card Services"
PARTNER_TEXT = "CANARY-PARTNER-BANKTEXT"


@pytest.fixture
def transfer_partner(seeded: dict[str, Any], migrated_engine: Engine) -> str:
    """A checking row and its exactly opposite card row 20 days later; the
    partners URL for the checking row."""
    out_id = _bank_row(
        migrated_engine,
        payee=PARTNER_PAYEE,
        amount=f"-{PARTNER_AMOUNT}",
        on=today() - timedelta(days=30),
        description=PARTNER_TEXT,
    )
    _bank_row(
        migrated_engine,
        payee=PARTNER_PAYEE,
        amount=PARTNER_AMOUNT,
        on=today() - timedelta(days=10),
        description=PARTNER_TEXT,
        account_path="liabilities.card",
    )
    # A second row the card counts as cleared: its cleared balance is a total,
    # which stays exact, and must not be the one row's own amount.
    _bank_row(
        migrated_engine,
        payee=PARTNER_PAYEE,
        amount="-4.06",
        on=today() - timedelta(days=11),
        description=PARTNER_TEXT,
        account_path="liabilities.card",
    )
    return f"/matching/transfer-partners?transaction_id={out_id}&account=liabilities.card"


SIGN_AMOUNT = "-58.63"
SIGN_BANK_TEXT = "CANARY-SIGN-BANKTEXT"


@pytest.fixture
def sign_change(seeded: dict[str, Any], migrated_engine: Engine) -> str:
    """A sign-change episode on checking, told as the importer tells it
    (``sign_changes.notify``): the original row's id."""
    from purser import db
    from purser.feed import sign_changes
    from purser.models import Account, RawFetch

    original = _bank_row(
        migrated_engine,
        payee=SIGN_PAYEE,
        amount=SIGN_AMOUNT,
        on=today(),
        description=SIGN_BANK_TEXT,
        content_hash="c" * 64,  # synthetic: the guard matched it, notify reads it
    )
    with db.get_sessionmaker()() as session:
        account = session.execute(
            select(Account).where(Account.path == "assets.checking")
        ).scalar_one()
        # The incoming copy's raw amount is the original's, negated.
        record = sign_changes.Mirrored(original, original, posted=True).record(
            account, RawFetch(id=uuid.uuid4()), today(), -Decimal(SIGN_AMOUNT)
        )
        sign_changes.notify(session, [record])
        session.commit()
    return str(original)


# A posted row voided with a private note (decision 174, #918): its zero
# head and the original carry ``void.note`` and ``void.amount``, which only
# ``include_voided`` lists and the detail route shows. Seeded so the canary
# exercises those paths rather than only their declarations.
VOID_PAYEE = "Thistledown Courier"
VOID_DESCRIPTION = "CANARY-VOID-DESC"
VOID_NOTE = "CANARY-VOID-NOTE the courier billed this twice"
VOID_MEMO = "CANARY-VOID-MEMO"
VOID_AMOUNT = "-29.83"
VOID_TEXTS = (VOID_PAYEE, VOID_DESCRIPTION, VOID_NOTE, VOID_MEMO)


@pytest.fixture
def voided(seeded: dict[str, Any], admin_client: TestClient) -> dict[str, str]:
    """A posted row on checking, voided by the signed-in person with reason
    ``other`` and a note: ``{"original": id, "zero": the VOID row's id}``."""
    resp = bank_text.post(
        admin_client,
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": VOID_AMOUNT,
            "date": (today() - timedelta(days=3)).isoformat(),
            "payee": VOID_PAYEE,
            "description": VOID_DESCRIPTION,
            "status": "posted",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    original = resp.json()["id"]
    # The person's memo (decision 413) is withheld with descriptions too.
    memo = admin_client.put(f"/transactions/{original}/memo", json={"memo": VOID_MEMO})
    assert memo.status_code == 200, memo.text
    resp = admin_client.post(
        f"/transactions/{original}/void",
        params={"withhold": "description"},
        json={"note": VOID_NOTE},
    )
    assert resp.status_code == 200, resp.text
    assert VOID_MEMO not in resp.text and VOID_DESCRIPTION not in resp.text, resp.text
    return {"original": original, "zero": resp.json()["voided_id"]}


# A hand-tracked position with every event shape that carries a price, fees
# or a basis (#667): a buy with fees that opens a lot, an award vest at a fair
# market value, a sale with fees drawn from that lot, and a reverse split
# whose fractional share leaves as cash in lieu. A trade's cash row and the
# lots' basis are single amounts as well; so are price and fees, since the
# shares times the price, plus or minus the fees, give the cash away.
HOLDING_SYMBOL = "CNRL"
BUY = {"quantity": "7", "price": "41.37", "fees": "4.83"}  # cash and lot basis 294.42
SELL = {"quantity": "2", "price": "47.61", "fees": "3.17"}  # proceeds 92.05
VEST = {"gross_quantity": "5", "withheld_quantity": "2", "fmv": "52.19"}  # basis 156.57
CASH_IN_LIEU = "17.23"
HOLDING_TEXTS = ("CANARY-PLAN-LOT", "CANARY-PLAN-AWARD", "CANARY-GRANT-REF")
HOLDING_AMOUNTS = (
    *(BUY["price"], BUY["fees"], "294.42"),
    *(SELL["price"], SELL["fees"], "92.05"),
    *("84.12", "7.93"),  # the sale's disposition: basis and gain
    *(VEST["fmv"], "156.57"),
    CASH_IN_LIEU,
)


# The broker's closed lots (decision 366), on their own account so no other
# route's totals equal them: one drawn from a captured lot (a lot's
# disposition row), one of its own (the lots page's `closed`), each with its
# proceeds, basis, gain and wash-sale adjustment.
CLOSED_SYMBOL = "CNRK"
CLOSED_LOT_PER_SHARE = "13.37"  # 10 shares: 133.70
CLOSED_DRAWN = {"quantity": "4", "proceeds": "71.19", "wash_sale_adjustment": "3.41"}
CLOSED_OWN = {
    "quantity": "2",
    "proceeds": "29.83",
    "cost_basis": "33.57",
    "wash_sale_adjustment": "1.97",
}
CLOSED_AMOUNTS = (
    *(CLOSED_DRAWN["proceeds"], CLOSED_DRAWN["wash_sale_adjustment"], "53.48", "17.71"),
    *(CLOSED_OWN["proceeds"], CLOSED_OWN["cost_basis"], CLOSED_OWN["wash_sale_adjustment"], "3.74"),
)


def _capture_lots(c: TestClient, account: str, body: dict[str, Any]) -> None:
    preview = c.post(f"/accounts/{account}/lot-captures", json=body)
    assert preview.status_code == 200 and not preview.json()["conflicts"], preview.text
    done = c.post(
        f"/accounts/{account}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200 and done.json()["applied"], done.text


@pytest.fixture
def closed_lots(admin_client: TestClient) -> dict[str, str]:
    """A feed position with a captured lot, a closed lot drawn from it and a
    closed lot of its own: the position and the lot."""
    import purser.db
    from tests.test_lots_feed import _account as feed_account
    from tests.test_lots_feed import _feed

    c = admin_client
    # Closed lots come from the broker's report on a feed account; the feed
    # is the count (10 shares, then 6 after the 4 drawn are sold).
    with purser.db.get_sessionmaker()() as session:
        made = feed_account(session)
        _feed(session, made, today() - timedelta(days=60), {CLOSED_SYMBOL: "10"})
        _feed(session, made, today() - timedelta(days=35), {CLOSED_SYMBOL: "6"})
        session.commit()
        account = str(made.id)
    acquired = (today() - timedelta(days=400)).isoformat()
    lot = {"acquired_on": acquired, "quantity": "10", "basis_per_share": CLOSED_LOT_PER_SHARE}
    _capture_lots(
        c,
        account,
        {
            "as_of": (today() - timedelta(days=50)).isoformat(),
            "captured_at": (now() - timedelta(minutes=5)).isoformat(),
            "completeness": "complete",
            "positions": [{"symbol": CLOSED_SYMBOL, "lots": [lot]}],
        },
    )
    sold = (today() - timedelta(days=40)).isoformat()
    _capture_lots(
        c,
        account,
        {
            "as_of": (today() - timedelta(days=5)).isoformat(),
            "captured_at": now().isoformat(),
            "completeness": "partial",
            "positions": [
                {
                    "symbol": CLOSED_SYMBOL,
                    "closed": [
                        {"acquired_on": acquired, "sold_on": sold, **CLOSED_DRAWN},
                        {
                            "acquired_on": (today() - timedelta(days=700)).isoformat(),
                            "sold_on": (today() - timedelta(days=45)).isoformat(),
                            **CLOSED_OWN,
                        },
                    ],
                }
            ],
        },
    )
    [held] = c.get(f"/accounts/{account}/positions", params={"symbol": CLOSED_SYMBOL}).json()
    position = held["id"]
    page = c.get(f"/positions/{position}/lots", params={"show_closed": True}).json()
    [own] = page["closed"]
    assert own["proceeds"] is not None and own["wash_sale_adjustment"] is not None, own
    [drawn_from] = page["lots"]
    rows = c.get(f"/lots/{drawn_from['id']}").json()["disposition_rows"]
    assert [row["wash_sale_adjustment"] for row in rows] == ["3.4100"], rows
    return {"position": position, "lot": drawn_from["id"]}


# A lot turning long-term within 90 days (#1346 A3): its figures, which
# the Tax tab's turning_long rows carry and withhold.
TURNING_PER_SHARE = "17.83"  # 3 shares: 53.49
TURNING_CLOSE = "21.37"  # 3 shares: 64.11, a gain of 10.62
# The value is the account's balance too (an aggregate other routes keep),
# so the scan looks for the lot's basis and gain.
TURNING_AMOUNTS = ("53.49", "10.62")


@pytest.fixture
def turning_lot(admin_client: TestClient) -> None:
    """A taxable account whose holdings are entered in Purser, holding one
    lot long from 30 days after the test's today."""
    import purser.db
    from purser import ledger
    from purser.holdings import captures, prices

    long_from = today() + timedelta(days=30)
    anniversary = long_from - timedelta(days=1)
    acquired = anniversary.replace(year=anniversary.year - 1)
    with purser.db.get_sessionmaker()() as session:
        account = ledger.create_account(
            session,
            name="Turning",
            type_="brokerage",
            path="assets.turning",
            actor_token_id=None,
        )
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        prices.record_price(
            session,
            symbol="CNRL",
            price_date=today() - timedelta(days=2),
            close=Decimal(TURNING_CLOSE),
            token=None,
        )
        capture = captures.LotCaptureIn(
            account=str(account.id),
            as_of=today() - timedelta(days=1),
            captured_at=now(),
            completeness="complete",
            positions=(
                captures.SymbolIn(
                    symbol="CNRL",
                    lots=(
                        captures.LotIn(
                            acquired_on=acquired,
                            quantity=Decimal(3),
                            basis_per_share=Decimal(TURNING_PER_SHARE),
                        ),
                    ),
                ),
            ),
        )
        planned = captures.preview(session, capture)
        captures.commit(session, capture, expect_hash=planned.plan_hash, token=None)
        session.commit()


@pytest.fixture
def holdings(admin_client: TestClient) -> dict[str, Any]:
    """Ids of the position, a lot, the award and the account, plus the price
    the cash-in-lieu sale was recorded at (cash in lieu / fraction)."""
    c = admin_client
    r = c.post("/accounts", json={"name": "Plan", "type": "brokerage", "path": "assets.plan"})
    assert r.status_code == 201, r.text
    account = r.json()["id"]
    assert c.patch(f"/accounts/{account}", json={"holdings_source": "manual"}).status_code == 200
    r = c.post(
        f"/accounts/{account}/positions",
        json={"symbol": HOLDING_SYMBOL, "as_of": (today() - timedelta(days=35)).isoformat()},
    )
    assert r.status_code == 201, r.text
    position = r.json()["id"]
    events = f"/positions/{position}/events"
    r = c.post(
        events,
        json={
            "kind": "buy",
            "occurred_on": (today() - timedelta(days=30)).isoformat(),
            **BUY,
            "funded_from": "cash",
            "lot": {"plan": HOLDING_TEXTS[0]},
        },
    )
    assert r.status_code == 201, r.text
    capture = {
        "as_of": (today() - timedelta(days=28)).isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": HOLDING_TEXTS[2],
                "symbol": HOLDING_SYMBOL,
                "granted_on": (today() - timedelta(days=400)).isoformat(),
                "granted_quantity": "20",
                "plan": HOLDING_TEXTS[1],
                "schedule": [
                    {"vest_date": (today() - timedelta(days=25)).isoformat(), "quantity": "5"},
                    {"vest_date": (today() + timedelta(days=200)).isoformat(), "quantity": "5"},
                ],
            }
        ],
    }
    preview = c.post(f"/accounts/{account}/award-captures", json=capture)
    assert preview.status_code == 200, preview.text
    done = c.post(
        f"/accounts/{account}/award-captures",
        json={**capture, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200 and done.json()["applied"], done.text
    [award] = c.get(f"/accounts/{account}/awards").json()["awards"]
    r = c.post(
        f"/awards/{award['id']}/vests",
        json={"vest_date": (today() - timedelta(days=25)).isoformat(), **VEST},
    )
    assert r.status_code == 200, r.text
    assert r.json()["position_id"] == position, r.text
    r = c.post(
        events,
        json={
            "kind": "sell",
            "occurred_on": (today() - timedelta(days=20)).isoformat(),
            **SELL,
            "lot_method": "fifo",
        },
    )
    assert r.status_code == 201, r.text
    # 8 shares, 1:3: 2.666667 shares, and the 0.666667 left over is sold.
    r = c.post(
        events,
        json={
            "kind": "split",
            "occurred_on": (today() - timedelta(days=10)).isoformat(),
            "split_numerator": 1,
            "split_denominator": 3,
            "cash_in_lieu": CASH_IN_LIEU,
            "lot_method": "fifo",
        },
    )
    assert r.status_code == 201, r.text
    in_lieu = r.json()["cash_in_lieu"]
    assert in_lieu is not None, r.text
    lots = c.get(f"/positions/{position}/lots", params={"status": "all"}).json()["lots"]
    bought = next(lot for lot in lots if lot["plan"] == HOLDING_TEXTS[0])
    return {
        "account": account,
        "position": position,
        "lot": bought["id"],
        "award": award["id"],
        "in_lieu_price": in_lieu["price"],
    }


class TestDeclarations:
    def test_the_walk_sees_every_read_route(self, admin_client: TestClient) -> None:
        """The checks below are only as good as the walk: it must find every
        GET the OpenAPI schema documents (a floor alone would not notice a
        router dropping out)."""
        found = {(r.path, m) for r in _read_routes(admin_client) for m in r.methods}
        assert len({p for p, _ in found}) >= MIN_READ_ROUTES, sorted(found)
        spec = admin_client.get("/openapi.json").json()
        documented = {
            (path, method.upper())
            for path, ops in spec["paths"].items()
            for method in ops
            if (method == "get" or (method == "post" and path in READ_POSTS))
            and path not in EXEMPT_PATHS
            and not path.startswith(EXEMPT_PREFIXES)
        }
        assert documented <= found, sorted(documented - found)

    def test_every_read_route_needs_read_scope(self, admin_client: TestClient) -> None:
        """A route that answers with the ledger needs ``read`` (or ``admin``),
        whatever else it needs: write alone never reads (#878). The upload
        previews need write as well. An administrator's own sign-in
        (``require_admin_session``, such as a Plaid link session's state)
        is the admin scope and more."""

        def calls(dependant: Any) -> set[Any]:
            out: set[Any] = set()
            for dep in dependant.dependencies:
                out |= {dep.call} | calls(dep)
            return out

        missing = [
            r.path
            for r in _read_routes(admin_client)
            if not calls(r.dependant) & {require_read, require_admin, require_admin_session}
        ]
        assert not missing, missing

    def test_every_read_route_declares_what_it_emits(self, admin_client: TestClient) -> None:
        """No default-open route: a read route without a disclosure
        declaration fails here, like an MCP tool without ``emits``."""
        missing = [r.path for r in _read_routes(admin_client) if _declared(r) is None]
        assert not missing, missing

    def test_declared_paths_name_fields_the_response_has(self, admin_client: TestClient) -> None:
        """A declared path the response lacks drops nothing, while the field
        it meant goes out beside a ``withheld`` that says it did not (#667:
        the position events route named ``[].proceeds`` and ``[].amount``,
        which its model has not, and missed ``[].price`` and ``[].fees``)."""
        spec = admin_client.get("/openapi.json").json()
        phantom = []
        for route in _read_routes(admin_client):
            emits = _declared(route)
            method = "get" if "GET" in route.methods else "post"
            responses = spec["paths"][route.path][method]["responses"]
            ok = next(body for code, body in sorted(responses.items()) if code.startswith("2"))
            json_answer = "application/json" in ok.get("content", {"application/json": {}})
            if route.path in NON_JSON or (not json_answer and emits.withholdable()):
                # A file's declared amounts name its columns (#1346); a file
                # that declares nothing (an icon) has nothing to check.
                assert not json_answer and route.path in NON_JSON, route.path
                columns = NON_JSON[route.path]
                phantom += [
                    (route.path, path)
                    for path in (*emits.description, *emits.amount, *emits.balance)
                    if path not in columns
                ]
                continue
            schema = _response_schema(spec, route.path, method)
            for path in (*emits.description, *emits.amount, *emits.balance, *emits.external_ids):
                if not _schema_has(spec, schema, _steps(path)):
                    phantom.append((route.path, path))
        assert not phantom, phantom

    def test_the_path_check_finds_a_phantom(self, admin_client: TestClient) -> None:
        """The check itself: a real field passes, a missing one fails, at any depth."""
        spec = admin_client.get("/openapi.json").json()
        schema = _response_schema(spec, "/lots/{lot_id}", "get")
        assert _schema_has(spec, schema, _steps("disposition_rows[].proceeds"))
        assert not _schema_has(spec, schema, _steps("disposition_rows[].amount"))
        assert not _schema_has(spec, schema, _steps("proceeds"))
        events = _response_schema(spec, "/positions/{position_id}/events", "get")
        assert _schema_has(spec, events, _steps("[].price"))
        assert not _schema_has(spec, events, _steps("[].amount"))

    def test_withholdable_routes_take_the_parameter(self, admin_client: TestClient) -> None:
        spec = admin_client.get("/openapi.json").json()
        for route in _read_routes(admin_client):
            emits = _declared(route)
            method = "get" if "GET" in route.methods else "post"
            params = {p["name"] for p in spec["paths"][route.path][method].get("parameters", [])}
            assert ("withhold" in params) == emits.withholdable(), route.path


def _urls(
    admin_client: TestClient,
    seeded: dict[str, Any],
    holdings: dict[str, Any],
    voided: dict[str, str],
) -> dict[str, str]:
    """A callable URL for each declared read route that can withhold."""
    accounts = {a["path"]: a["id"] for a in admin_client.get("/accounts").json()}
    checking = accounts["assets.checking"]
    loan = accounts["liabilities.example_loan"]
    rate = admin_client.post(
        f"/accounts/{loan}/loan-terms/rates",
        json={
            "effective_on": (today() + timedelta(days=8)).isoformat(),
            "annual_rate": "5.75",
            "payment": LOAN_RATE_PAYMENT,
            "note": LOAN_RATE_NOTE,
        },
    )
    assert rate.is_success, rate.text
    position = holdings["position"]
    tx = seeded["tx_ids"][0]
    schedule = seeded["schedules"][0]
    instance = admin_client.get(f"/transactions/{seeded['instance']}").json()
    # A transfer rule's standing links (decision 241): their amounts.
    pair_rule = admin_client.post(
        "/rules",
        json={
            "type": "transfer_link",
            "pair_account_a": checking,
            "pair_account_b": accounts["liabilities.card"],
        },
    )
    assert pair_rule.status_code == 201, pair_rule.text
    from tests.test_agent_requests import create_request

    request_id = create_request(admin_client)["id"]
    return {
        "/agent-requests": "/agent-requests",
        "/agent-requests/{id}": f"/agent-requests/{request_id}",
        "/agent-requests/{id}/changes": f"/agent-requests/{request_id}/changes",
        "/accounts": "/accounts",
        "/accounts/{account_id}": f"/accounts/{accounts['liabilities.card']}",
        "/transactions": "/transactions",
        "/transactions/review-batch": "/transactions/review-batch",
        "/transactions/{tx_id}": f"/transactions/{tx}",
        "/transactions/{tx_id}/split/candidates": (
            f"/transactions/{tx}/split/candidates?account=liabilities.card"
        ),
        # The voided row's history (#981): its void's detail quotes the
        # private note, and the payee's name may appear in rendered text.
        "/transactions/{transaction_id}/history": f"/transactions/{voided['zero']}/history",
        "/accounts/{account_id}/balance/series": f"/accounts/{checking}/balance/series",
        # What a reconcile can include (#1612): the plan's waiting split lines,
        # with their payees and bank text.
        "/accounts/{account_id}/not-cleared": (
            f"/accounts/{accounts.get('assets.sbplan', checking)}/not-cleared"
        ),
        "/accounts/{account_id}/loan-terms": f"/accounts/{loan}/loan-terms",
        "/accounts/{account_id}/payoff": f"/accounts/{loan}/payoff?extra=15.00",
        # The card's statement cycle (#698): its statements' balances owed.
        "/accounts/{account_id}/statement-cycle": (
            f"/accounts/{accounts['liabilities.card']}/statement-cycle"
        ),
        "/matching/proposed": "/matching/proposed",
        "/matching/unmatched": "/matching/unmatched",
        # A late bill as its actions read it, and the bank rows that could
        # settle it (#1188).
        "/expected/{transaction_id}": f"/expected/{seeded['late_bill']}",
        "/expected/{transaction_id}/candidates": (
            f"/expected/{seeded['late_bill']}/candidates?days=365"
        ),
        "/matching/transfer-candidates": "/matching/transfer-candidates",
        "/matching/auto-confirmed": "/matching/auto-confirmed",
        "/suggestions/attached-automatically": "/suggestions/attached-automatically",
        "/schedules": "/schedules",
        "/schedules/match-preview": "/schedules/match-preview",
        "/schedules/next-payments": "/schedules/next-payments",
        "/schedules/amount-form": f"/schedules/amount-form?schedule_id={schedule}",
        "/schedules/{schedule_id}": f"/schedules/{schedule}",
        "/schedules/instances/{transaction_id}/certainty": (
            f"/schedules/instances/{seeded['instance']}/certainty"
        ),
        "/schedules/{schedule_id}/occurrences/{occurrence_date}/certainty": (
            f"/schedules/{schedule}/occurrences/{instance['date']}/certainty"
        ),
        "/forecast": "/forecast?account=assets.checking&days=30",
        "/accounts/{account_id}/bank-feed": f"/accounts/{checking}/bank-feed",
        "/attention/late-transfers": "/attention/late-transfers",
        # The account's chart read (#1333): the forecast's events.
        "/accounts/{account_id}/charts/balance": (
            f"/accounts/{checking}/charts/balance?history=3m&forecast=30"
        ),
        "/suggestions": "/suggestions",
        "/suggestions/{suggestion_id}": f"/suggestions/{seeded['suggestion']}",
        "/rules": "/rules",
        "/rules/{rule_id}/links": f"/rules/{pair_rule.json()['id']}/links",
        # Every seeded event in one page, the sign change included (#638).
        "/events": "/events?limit=500",
        # The seeded position, lot and award (#667): each route answers 200
        # with the shapes that carry a price, fees, a basis or a vest's value.
        "/accounts/{account_id}/awards": (
            f"/accounts/{holdings['account']}/awards?include_vests=true"
        ),
        "/positions/{position_id}/lots": f"/positions/{position}/lots?status=all",
        "/positions/{position_id}/events": f"/positions/{position}/events",
        "/lots/{lot_id}": f"/lots/{holdings['lot']}",
        # A lot's own figures are the route's withholdable amounts (#1344).
        "/investments/performance": f"/investments/performance?lot={holdings['lot']}&period=1y",
        "/awards/{award_id}": f"/awards/{holdings['award']}",
        # The seeded active budget (#706): its name and notes, and its lines'
        # own targets, as the MCP budget tools withhold them.
        "/budgets": "/budgets",
        "/budgets/{budget_id}": "/budgets/active?history=true",
        "/budgets/{budget_id}/status": "/budgets/active/status",
        "/budgets/{budget_id}/charts/actual": "/budgets/active/charts/actual",
        "/budgets/{budget_id}/history": "/budgets/active/history",
        "/budgets/suggest": "/budgets/suggest",
        # Payee groups (#819): names are withheld by value; group totals are
        # aggregates (AGGREGATE_KEYS below).
        "/spending/summary": "/spending/summary?group_by=payee",
        # Every seeded payee with a use, to complete one (#1591).
        "/payees": "/payees?limit=50",
        "/payees/manage": f"/payees/manage?q={PAYEES[0]}",
        # The year's sales across the taxable accounts (#1346): the closed
        # lots' drawn and own sales and the cash-in-lieu sale, and the same
        # year as a CSV, which refuses withholding (NON_JSON below).
        "/investments/tax/sales": f"/investments/tax/sales?year={_sales_year()}",
        "/investments/tax/sales.csv": f"/investments/tax/sales.csv?year={_sales_year()}",
        # The lots not sold yet (#1346 A2): the seeded lots entered in Purser and
        # the feed position's lot the closed lots drew on.
        "/investments/tax/unsold": "/investments/tax/unsold?view=lot",
        # The tiles and the lot turning long-term (#1346 A3, turning_lot).
        "/investments/tax": "/investments/tax",
        # What if I sell (#1347): the seeded position's lots, by POST_BODIES.
        "/positions/{position_id}/sell-estimate": f"/positions/{position}/sell-estimate",
    }


def _sales_year() -> int:
    """The year of the closed lots' sales (``closed_lots``)."""
    return (today() - timedelta(days=40)).year


# Reads with a body (READ_POSTS) the walk posts: what if one seeded share is
# sold by first in (#1347), so a lot piece carries its basis and plan.
POST_BODIES: dict[str, dict[str, str]] = {
    "/positions/{position_id}/sell-estimate": {"quantity": "1", "method": "fifo"},
    # What a new schedule on the seeded account would match (#1622).
    "/schedules/match-preview": {
        "account": "assets.checking",
        "rrule": "FREQ=WEEKLY",
        "payee": "canary",
        "amount": "-1.00",
    },
    # What a payment of everything the seeded card owes would plan (#1900).
    "/schedules/next-payments": {
        "account": "assets.checking",
        "rrule": "FREQ=WEEKLY",
        "counterparty_account": "liabilities.card",
        "amount_from": "current_balance",
    },
}
# What each answers with, so an empty one never passes for a scrubbed one.
POST_ROWS = {
    "/positions/{position_id}/sell-estimate": "lots",
    "/schedules/match-preview": "rows",
    "/schedules/next-payments": "payments",
}


# Reads whose answer is not JSON (#1346): DisclosureMiddleware scrubs JSON
# only, so such a route answers 422 when asked to withhold what it declares,
# and its declared amounts name its own columns rather than schema fields.
NON_JSON = {"/investments/tax/sales.csv": tax.CSV_HEADER}


# Aggregates a route keeps under withhold=amount by decision (DESIGN §3.8,
# decision 143: history facts are aggregates, on MCP as on REST). The
# evidence seed lands one bank row a month in one category on purpose (a
# detected schedule), so a month's total there is that row's amount; these
# keys are left out of the leak scan, and everything else in the route is
# scanned (its suggested and scheduled amounts must be withheld).
AGGREGATE_KEYS = {
    "/budgets/suggest": ("total", "mean", "median", "low", "high", "trailing_12_total"),
    # A payee group's total, like the MCP spending_summary row's (#819): a
    # payee the seed pays once has that row's amount as its total.
    "/spending/summary": ("total",),
}


# Top-level aggregates a route keeps under withhold=amount (decision 369):
# the totals by term of a year's sales, which are one sale's figures when a
# term has one sale.
AGGREGATE_FIELDS = {
    "/investments/tax/sales": ("totals",),
    "/investments/tax/unsold": ("totals",),
    "/investments/tax": ("sold", "not_sold", "income", "losses"),
    # A sale estimate's totals (#1347): one lot piece's figures when it draws one.
    "/positions/{position_id}/sell-estimate": ("proceeds", "cost_basis", "gain", "terms"),
}


def _without_aggregates(path: str, body: str) -> str:
    keys = AGGREGATE_KEYS.get(path)
    fields = AGGREGATE_FIELDS.get(path)
    if not keys and not fields:
        return body
    data = json.loads(body)
    for key in fields or ():
        data.pop(key, None)
    keys = keys or ()
    for row in data.get("rows", []) + data.get("groups", []):
        for key in keys:
            row.pop(key, None)
    return json.dumps(data)


# Withholdable routes the seed leaves empty, so the canary proves nothing for
# them yet: no transfer candidate pair is seeded, and no rule-made link (a
# rule's links list it, decision 241; test_transfer_rule_edits covers the
# shape). Every other route must
# answer with seeded data (a row attached to a split line automatically is,
# #627 release review M1).
UNSEEDED = {"/matching/transfer-candidates", "/rules/{rule_id}/links"}


class TestCanary:
    # Plaid ships switched off (#1030): on here, so the walk reads GET /plaid.
    @pytest.mark.usefixtures("plaid_enabled")
    def test_no_route_discloses_a_withheld_field(
        self,
        seeded: dict[str, Any],
        evidence_cards: dict[str, str],
        holdings: dict[str, Any],
        sign_change: str,
        voided: dict[str, str],
        # Before split_backing_seed, which swaps httpx.Client for its mock
        # SimpleFIN bridge for the rest of the test.
        plaid_history: dict[str, Any],
        split_backing_seed: dict[str, str],
        budget_over: None,
        history_row: str,
        transfer_partner: str,
        closed_lots: dict[str, str],
        turning_lot: None,
        admin_client: TestClient,
    ) -> None:
        withholdable = {r.path for r in _read_routes(admin_client) if _declared(r).withholdable()}
        assert withholdable, "the walk found no withholdable route"
        urls = _urls(admin_client, seeded, holdings, voided)
        # The merges a split backing seed's automatic matches made (#1042).
        import purser.db
        from purser.models import Merge

        with purser.db.get_sessionmaker()() as session:
            merge_id = session.execute(select(Merge.id).limit(1)).scalar_one()
        urls["/merges"] = "/merges"
        urls["/merges/{merge_id}"] = f"/merges/{merge_id}"
        urls["/matching/transfer-partners"] = transfer_partner
        competitor = f"/matching/competing-proposal/{evidence_cards['match']}"
        assert (
            admin_client.get(competitor)
            .json()["draft"]["posted_description"]
            .startswith(MATCH_BANK_TEXT)
        )
        urls["/matching/competing-proposal/{suggestion_id}"] = competitor
        source_match_id = admin_client.get(competitor).json()["source_match_id"]
        urls["/matching/{match_id}/preview"] = f"/matching/{source_match_id}/preview"
        urls["/suggestions"] = "/suggestions?attention=true"
        assert withholdable <= set(urls), withholdable - set(urls)
        extra = {
            "extra_texts": (
                EVIDENCE_TEXTS
                + HOLDING_TEXTS
                + VOID_TEXTS
                + BACKING_PAYEES
                + BACKING_TEXTS
                + (SIGN_BANK_TEXT, PARTNER_TEXT, PARTNER_PAYEE, LOAN_RATE_NOTE)
                + (*PLAID_TEXTS, *PLAID_IDS)
            ),
            "extra_amounts": (
                EVIDENCE_AMOUNTS
                + MATCH_AMOUNTS
                + RULE_AMOUNTS
                + HOLDING_AMOUNTS
                + CLOSED_AMOUNTS
                + TURNING_AMOUNTS
                + BACKING_AMOUNTS
                + (
                    holdings["in_lieu_price"],
                    SIGN_AMOUNT,
                    VOID_AMOUNT,
                    BUDGET_OVER_ROW,
                    PARTNER_AMOUNT,
                    LOAN_RATE_PAYMENT,
                )
                + tuple(PLAID_AMOUNTS)
            ),
        }
        leaks = []
        empty = []
        for path in sorted(withholdable):
            url = urls[path]
            sep = "&" if "?" in url else "?"
            if path in POST_BODIES:
                r = admin_client.post(
                    f"{url}{sep}withhold={ALL}", json=POST_BODIES[path], headers=_bearer(seeded)
                )
                assert r.status_code == 200 and r.json()[POST_ROWS[path]], (path, r.text)
            else:
                r = admin_client.get(f"{url}{sep}withhold={ALL}", headers=_bearer(seeded))
            if path in NON_JSON:
                # Nothing can be dropped from a file: it is refused, whole.
                assert r.status_code == 422, (path, r.text)
                leaks += _leaks(path, r.text, **extra)
                continue
            assert r.status_code == 200, (path, r.text)
            if r.json() in ([], {}):
                empty.append(path)
            if path == "/investments/tax/sales":
                # The closed lots and the cash-in-lieu sale are rows, or the
                # walk proves nothing about a sale's amounts (#1346).
                assert len(r.json()["rows"]) >= 2, r.text
            if path == "/investments/tax/unsold":
                assert len(r.json()["lots"]) >= 2, r.text
            if path == "/investments/tax":
                assert r.json()["turning_long"], r.text
            if path == "/events":
                # The walk must see the sign change, or it proves nothing
                # about its pairs (#638), and an attach, a detach and a held
                # true-up, or nothing about theirs (#627).
                seen = {e["type"] for e in r.json()}
                assert {
                    "feed.sign_changed",
                    "merge.created",
                    "merge.removed",
                    "account.balance_adjusted",
                    "account.starting_balance_set",
                } <= seen, sorted(seen)
                # A starting balance's own amounts go (decision 194: a Plaid
                # history lands with one).
                for event in r.json():
                    if event["type"] == "account.starting_balance_set":
                        assert not {"amount", "previous_amount"} & set(event["payload"]), event
            leaks += _leaks(path, _without_aggregates(path, r.text), **extra)
        # The closed lots (decision 366): the lots page's own, and a lot's
        # disposition row drawn by a capture.
        for path in (
            f"/positions/{closed_lots['position']}/lots?show_closed=true",
            f"/lots/{closed_lots['lot']}",
        ):
            sep = "&" if "?" in path else "?"
            r = admin_client.get(f"{path}{sep}withhold={ALL}", headers=_bearer(seeded))
            assert r.status_code == 200, (path, r.text)
            leaks += _leaks(path, r.text, **extra)
        # Each evidence-bearing card through the detail route, too.
        for kind, card in sorted(evidence_cards.items()):
            r = admin_client.get(f"/suggestions/{card}?withhold={ALL}", headers=_bearer(seeded))
            assert r.status_code == 200, r.text
            assert r.json()["evidence"]["occurrences"], kind
            leaks += _leaks(f"/suggestions/{{id}} ({kind})", r.text, **extra)
        # A card's chart read (#1333): its limit goes with amounts, as on
        # every account read, and so does how far over it the most owed is.
        card = next(a for a in admin_client.get("/accounts").json() if a["type"] == "credit_card")
        patched = admin_client.patch(f"/accounts/{card['id']}", json={"credit_limit": CARD_LIMIT})
        assert patched.status_code == 200, patched.text
        url = f"/accounts/{card['id']}/charts/balance?history=3m&forecast=30"
        full = admin_client.get(url, headers=_bearer(seeded)).json()
        assert (
            full["credit_limit"] is not None and full["tiles"]["lowest"]["over_limit"] is not None
        )
        r = admin_client.get(f"{url}&withhold={ALL}", headers=_bearer(seeded))
        assert r.status_code == 200, r.text
        assert "credit_limit" not in r.json() and "over_limit" not in r.json()["tiles"]["lowest"]
        assert any(a["kind"] == "over_limit" for a in full["alerts"]), full["alerts"]
        assert not any(a["kind"] == "over_limit" for a in r.json()["alerts"]), r.text
        leaks += _leaks(
            "/accounts/{account_id}/charts/balance (card)", r.text, extra_amounts=(CARD_LIMIT,)
        )
        assert not leaks, leaks
        # The seeded history's details (#1003), withholding everything and
        # amounts alone: a whole-number amount in its free text is withheld.
        for fields in (ALL, "amount"):
            r = admin_client.get(
                f"/transactions/{history_row}/history?withhold={fields}", headers=_bearer(seeded)
            )
            assert r.status_code == 200, r.text
            assert_history_withheld(r.json(), fields.split(","))
        # A 404 or an empty answer passes the leak check without proving
        # anything, so every route must reach seeded data (#667).
        assert set(empty) <= UNSEEDED, sorted(set(empty) - UNSEEDED)
        # Control: without withhold the Plaid rows come with their text and
        # amounts, so the withheld walk above really read them.
        full = admin_client.get(
            f"/transactions?account={plaid_history['paths']['acct-ira']}&limit=200",
            headers=_bearer(seeded),
        ).text
        assert PLAID_TEXTS[0] in full and _amount_at(full, "38.17") >= 0, full[:500]
        # The holding of a security with no ticker and no name is in the
        # portfolio under its tag (#1013), so the walk below reads it.
        portfolio = admin_client.get("/holdings/portfolio", headers=_bearer(seeded)).text
        assert "UNKNOWN #" in portfolio, portfolio[:500]
        # Every other read route (they emit nothing withholdable) and the
        # Plaid accounts' own: no Plaid row's text or amount, no Plaid
        # id and no mask, with the history in the ledger (#688 slice 2).
        plaid = {
            "extra_texts": (*PLAID_TEXTS, *PLAID_IDS),
            "extra_amounts": tuple(PLAID_AMOUNTS),
        }
        paths = sorted(
            r.path
            for r in _read_routes(admin_client)
            if "GET" in r.methods and "{" not in r.path and r.path not in withholdable
        )
        paths += [f"/accounts/{account}" for account in plaid_history["accounts"].values()] + [
            "/connections/inventory"
        ]
        query = {
            "/networth/series": (
                f"?start={(today() - timedelta(days=30)).isoformat()}&end={today().isoformat()}"
            ),
            "/prices": "?symbol=AAAX",
            "/charts/spending": (
                f"?start={(today() - timedelta(days=365)).isoformat()}&end={today().isoformat()}"
            ),
            "/transactions/selection": f"?id={plaid_history['marked_buy']}",
        }
        for path in paths:
            r = admin_client.get(path + query.get(path, ""), headers=_bearer(seeded))
            # An admin route refuses the agent's token: its refusal is checked.
            assert r.status_code in (200, 403), (path, r.text)
            leaks += [
                (path, found)
                for found in (
                    _plaid_leaks(path, r.text, **plaid)
                    + plaid_fake.mask_leaks(r.text, item_id=PLAID_ITEM)
                )
            ]
        assert not leaks, leaks

    def test_every_decimal_an_event_carries_is_declared(
        self,
        seeded: dict[str, Any],
        evidence_cards: dict[str, str],
        holdings: dict[str, Any],
        sign_change: str,
        voided: dict[str, str],
        # Before split_backing_seed, which swaps httpx.Client for its mock
        # SimpleFIN bridge for the rest of the test.
        plaid_history: dict[str, Any],
        split_backing_seed: dict[str, str],
        budget_over: None,
        admin_client: TestClient,
    ) -> None:
        """Through the route, on the canary's seed: under ``withhold=amount``
        the only decimals left in an event are those its type declares kept
        on purpose (``purser.event_registry``: balances, and figures that are
        not money). Strict emission checks every payload any test emits
        against the same registry, and ``tests/test_event_registry.py`` reads
        every emitted type from the source (#979); this is the end-to-end
        reading of what an integration receives. MCP events/poll and agent
        webhooks serve the catalog's projection of the same events: what they
        leave under ``amount`` is only what each catalog type keeps."""
        from purser import db, event_catalog, event_registry, event_subscriptions
        from purser.models import Event

        full = admin_client.get("/events?limit=500", headers=_bearer(seeded)).json()
        assert len(full) < 500  # one page holds every seeded event
        assert {
            "merge.created",
            "merge.removed",
            "account.balance_adjusted",
            "feed.sign_changed",
            "transaction.voided",
            "account.starting_balance_set",
            "budget.threshold",
        } <= {e["type"] for e in full}
        private = admin_client.get(
            "/events?limit=500&withhold=amount", headers=_bearer(seeded)
        ).json()
        assert [e["id"] for e in private] == [e["id"] for e in full]
        undeclared: dict[str, set[str]] = {}
        for event in private:
            kept = event_registry.declared(event["type"]).kept_decimals
            for path, _value in _decimals(event["payload"], "[].payload"):
                if path.removeprefix("[].payload.") not in kept:
                    undeclared.setdefault(path, set()).add(event["type"])
        assert not undeclared, undeclared
        served: dict[str, set[str]] = {}
        with db.get_sessionmaker()() as session:
            for event in session.execute(select(Event)).scalars():
                kind = event_catalog.get(event.type)
                if kind is None:
                    continue  # not in the catalog: never polled or delivered
                data = event_subscriptions.occurrence(session, kind, event, {"amount"})["data"]
                for path, _value in _decimals(data, ""):
                    if path.lstrip(".") not in kind.kept:
                        served.setdefault(event.type, set()).add(path)
        assert not served, served

    def test_a_budget_lines_own_figures_are_withheld_from_its_event(
        self, seeded: dict[str, Any], budget_over: None, admin_client: TestClient
    ) -> None:
        """``budget.threshold`` names the line's target and what its schedules
        still expect: budget_status withholds both per line, and so do
        ``GET /events``, MCP events/poll and agent webhooks; the actual (the
        category's spending, an aggregate) stays (#979)."""
        from purser import db, event_catalog, event_subscriptions
        from purser.models import Event

        url = "/events?type=budget.threshold&limit=50"
        full = admin_client.get(url, headers=_bearer(seeded)).json()
        line = next(e for e in full if e["payload"]["category"] == "expenses.groceries")
        assert Decimal(line["payload"]["budget"]) == Decimal(BUDGET_LINE_TARGET)
        assert {"scheduled_remaining", "actual"} <= set(line["payload"])
        private = admin_client.get(f"{url}&withhold=amount", headers=_bearer(seeded)).json()
        for item in private:
            assert not {"budget", "scheduled_remaining"} & set(item["payload"]), item
            assert "actual" in item["payload"] and item["withheld"] == ["amount"], item
        kind = event_catalog.get("budget.threshold")
        assert kind is not None
        with db.get_sessionmaker()() as session:
            event = session.get(Event, uuid.UUID(line["id"]))
            assert event is not None
            served = event_subscriptions.occurrence(session, kind, event, {"amount"})["data"]
            plain = event_subscriptions.occurrence(session, kind, event, set())["data"]
        assert Decimal(plain["budget"]) == Decimal(BUDGET_LINE_TARGET)
        assert not {"budget", "scheduled_remaining"} & set(served), served
        assert "actual" in served and served["withheld"] == ["amount"], served

    def test_a_void_keeps_its_note_and_amount_back(
        self, seeded: dict[str, Any], voided: dict[str, str], admin_client: TestClient
    ) -> None:
        """``void.note`` and ``void.amount`` (and the voided row's own payee,
        text and amount) are withheld on every read that shows a void: the
        register with ``include_voided`` and the detail of either row."""
        urls = {
            "list": "/transactions?include_voided=true&status=posted",
            "zero": f"/transactions/{voided['zero']}",
            "original": f"/transactions/{voided['original']}",
        }
        # Full detail first: the seed really reaches the void's note and
        # amount, so the withheld calls below prove something.
        listed = admin_client.get(urls["list"]).json()["items"]
        void = next(i["void"] for i in listed if i["id"] == voided["zero"])
        assert void["note"] == VOID_NOTE and Decimal(void["amount"]) == Decimal(VOID_AMOUNT)
        detail = admin_client.get(urls["zero"]).json()
        assert detail["void"]["note"] == VOID_NOTE, detail
        leaks = []
        for name, url in urls.items():
            sep = "&" if "?" in url else "?"
            r = admin_client.get(f"{url}{sep}withhold={ALL}", headers=_bearer(seeded))
            assert r.status_code == 200, (name, r.text)
            assert voided["zero"] in r.text or voided["original"] in r.text, (name, r.text)
            leaks += _leaks(name, r.text, extra_texts=VOID_TEXTS, extra_amounts=(VOID_AMOUNT,))
        assert not leaks, leaks

    def test_a_history_names_the_note_it_left_out(
        self, seeded: dict[str, Any], voided: dict[str, str], admin_client: TestClient
    ) -> None:
        """A transaction's history renders a change's detail itself (#981):
        the void's note is in it in full detail, and a call that withholds
        descriptions gets the change without it, named in ``withheld`` and in
        the call row's privacy record."""
        url = f"/transactions/{voided['zero']}/history"
        # The void, then the memo the fixture set before it (decision 413).
        void, memo = admin_client.get(url).json()["changes"]
        assert memo["label"] == "Memo added"
        assert void["action"] == "voided" and void["detail"] == VOID_NOTE
        r = admin_client.get(f"{url}?withhold=description", headers=_bearer(seeded))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["changes"][0]["detail"] == "note withheld"
        assert body["withheld"] == ["description"]
        assert not _leaks(url, r.text, extra_texts=VOID_TEXTS)
        call = next(
            item
            for item in admin_client.get("/audit/activity", params={"view": "technical"}).json()[
                "items"
            ]
            if item["action"] == "GET /transactions/{transaction_id}/history"
            and item["privacy"]
            and item["privacy"]["requested"] == ["description"]
        )
        assert call["privacy"]["withheld"] == ["description"]
        assert "description" not in call["privacy"]["identifiable"]

    def test_a_history_withholds_amounts_its_free_text_quotes(
        self, seeded: dict[str, Any], quoting: dict[str, str], admin_client: TestClient
    ) -> None:
        """#981: a description edit and a void's note that quote the row's
        amount lose it under ``withhold=amount``; the answer and the call
        row name ``amount``."""
        for tx in (quoting["edited"], quoting["zero"]):
            r = admin_client.get(
                f"/transactions/{tx}/history?withhold=amount", headers=_bearer(seeded)
            )
            assert r.status_code == 200, r.text
            assert _amount_at(r.text, "42.17") < 0
            assert_quoted_amount_withheld(r.json())
        calls = [
            item
            for item in admin_client.get("/audit/activity", params={"view": "technical"}).json()[
                "items"
            ]
            if item["action"] == "GET /transactions/{transaction_id}/history"
            and item["privacy"]
            and item["privacy"]["requested"] == ["amount"]
        ]
        assert len(calls) == 2 and all(c["privacy"]["withheld"] == ["amount"] for c in calls)

    def test_withholding_amounts_drops_them_from_suggestion_evidence(
        self,
        seeded: dict[str, Any],
        evidence_cards: dict[str, str],
        admin_client: TestClient,
    ) -> None:
        """``withheld: ["amount"]`` is only true when the evidence lost its
        amounts; the dates, cadence and descriptions stay (#648 M2)."""
        card = evidence_cards["schedule"]
        full = admin_client.get(f"/suggestions/{card}", headers=_bearer(seeded)).json()
        assert all("amount" in o for o in full["evidence"]["occurrences"])
        private = admin_client.get(
            f"/suggestions/{card}?withhold=amount", headers=_bearer(seeded)
        ).json()
        assert private["withheld"] == ["amount"]
        occurrences = private["evidence"]["occurrences"]
        assert occurrences and all(set(o) >= {"date"} and "amount" not in o for o in occurrences)
        statistics = private["evidence"]["amount"]
        assert not {"typical", "latest", "low", "high"} & set(statistics)
        assert "price_changed" in statistics
        assert private["evidence"]["cadence"] == full["evidence"]["cadence"]

        match = evidence_cards["match"]
        private = admin_client.get(
            f"/suggestions/{match}?withhold=description", headers=_bearer(seeded)
        ).json()
        assert private["withheld"] == ["description"]
        (occurrence,) = private["evidence"]["occurrences"]
        assert "description" not in occurrence and "amount" in occurrence
        assert MATCH_BANK_TEXT not in json.dumps(private)
        full = admin_client.get(f"/suggestions/{match}", headers=_bearer(seeded)).json()
        assert full["evidence"]["occurrences"][0]["description"].startswith(MATCH_BANK_TEXT)

    def test_a_sign_change_event_loses_what_the_bank_sent(
        self, seeded: dict[str, Any], sign_change: str, admin_client: TestClient
    ) -> None:
        """A feed.sign_changed event's pairs carry one bank line's amount
        before and after the flip (``was``, ``now``): withheld with amounts,
        and named; the pair's date, original and outcome stay (#638)."""
        url = "/events?type=feed.sign_changed"
        (full,) = admin_client.get(url, headers=_bearer(seeded)).json()
        (pair,) = full["payload"]["pairs"]
        assert (pair["was"], pair["now"]) == ("-58.6300", "58.6300")
        assert "withheld" not in full
        (private,) = admin_client.get(f"{url}&withhold=amount", headers=_bearer(seeded)).json()
        (pair,) = private["payload"]["pairs"]
        assert not {"was", "now"} & set(pair), pair
        assert pair["original_id"] == sign_change and pair["outcome"] == "skipped"
        assert private["withheld"] == ["amount"]
        # MCP events/poll and agent webhook deliveries serve the catalog's
        # projection, which carries counts and dates and never the pairs,
        # even when nothing is withheld.
        from purser import db, event_catalog, event_subscriptions
        from purser.models import Event

        kind = event_catalog.get("feed.sign_changed")
        assert kind is not None
        with db.get_sessionmaker()() as session:
            event = session.get(Event, uuid.UUID(full["id"]))
            assert event is not None
            served = json.dumps(event_subscriptions.occurrence(session, kind, event, set()))
        assert "pairs" not in served and _amount_at(served, SIGN_AMOUNT) < 0, served

    def test_position_events_keep_the_shares_and_drop_price_fees_and_basis(
        self, seeded: dict[str, Any], holdings: dict[str, Any], admin_client: TestClient
    ) -> None:
        """Shares are not money, but shares times a price, plus or minus the
        fees, is a trade's cash, and a split's cash in lieu is its fraction
        times a price chosen to give that cash exactly (#667)."""
        url = f"/positions/{holdings['position']}/events"
        full = admin_client.get(url, headers=_bearer(seeded)).json()
        assert {"buy", "sell", "vest", "split"} <= {e["kind"] for e in full}
        lieu = next(e for e in full if e["in_lieu_of"])
        cash = (Decimal(lieu["price"]) * Decimal(lieu["quantity"])).quantize(Decimal("0.01"))
        assert cash == Decimal(CASH_IN_LIEU)  # what the seed proves the route must hide
        private = admin_client.get(f"{url}?withhold=amount", headers=_bearer(seeded)).json()
        assert [e["id"] for e in private] == [e["id"] for e in full]
        for before, after in zip(full, private, strict=True):
            assert after["withheld"] == ["amount"], after
            assert not {"price", "fees", "cost_basis"} & set(after), after
            assert after["quantity"] == before["quantity"]
        vest = next(e for e in private if e["kind"] == "vest")
        assert (vest["gross_quantity"], vest["withheld_quantity"]) == (
            "5.0000000000",
            "2.0000000000",
        )

    def test_award_vests_drop_their_fair_market_value(
        self, seeded: dict[str, Any], holdings: dict[str, Any], admin_client: TestClient
    ) -> None:
        """A vest's net shares times its fair market value is the basis of the
        lot it opened, which the lot routes withhold (#667)."""
        detail = f"/awards/{holdings['award']}"
        listing = f"/accounts/{holdings['account']}/awards?include_vests=true"
        for url, vests in (
            (f"{detail}?", lambda body: body["vests"]),
            (f"{listing}&", lambda body: body["awards"][0]["vests"]),
        ):
            full = vests(admin_client.get(url, headers=_bearer(seeded)).json())
            assert any(v["vested_fmv"] is not None for v in full), url
            body = admin_client.get(f"{url}withhold=amount", headers=_bearer(seeded)).json()
            private = vests(body)
            assert body["withheld"] == ["amount"], url
            assert private and all("vested_fmv" not in v for v in private), url
            assert [v["vested_net"] for v in private] == [v["vested_net"] for v in full]

    def test_without_withhold_the_response_is_full_detail(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        r = admin_client.get("/transactions", headers=_bearer(seeded))
        body = r.json()
        assert "withheld" not in body
        assert any(i["payee"] == "Zephyrine Bakery" for i in body["items"])
        assert all("amount" in i for i in body["items"])

    def test_withhold_names_exactly_what_it_left_out(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        tx = seeded["tx_ids"][0]
        r = admin_client.get(f"/transactions/{tx}?withhold=amount", headers=_bearer(seeded))
        body = r.json()
        assert body["withheld"] == ["amount"]
        assert body["payee"] == "Zephyrine Bakery" and body["description"] == "CANARY-DESC-ALPHA"
        assert "amount" not in body and all("amount" not in leg for leg in body["postings"])

        r = admin_client.get(
            "/transactions?withhold=payee&withhold=description", headers=_bearer(seeded)
        )
        body = r.json()
        assert body["withheld"] == ["description", "payee"]
        assert all(i["payee"].startswith("py_") for i in body["items"] if i["payee"])
        assert all("description" not in i for i in body["items"])
        assert all("amount" in i for i in body["items"])

    def test_an_unknown_field_is_refused(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        r = admin_client.get("/transactions?withhold=memo", headers=_bearer(seeded))
        assert r.status_code == 422 and "unknown withhold field" in r.text

    def test_the_web_app_is_unaffected(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        """A signed-in session never passes withhold and sees full detail."""
        body = admin_client.get("/transactions").json()
        assert any(i["payee"] == "Zephyrine Bakery" for i in body["items"])

    def test_balance_series_collapses_to_end_of_day_without_amounts(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        accounts = {a["path"]: a["id"] for a in admin_client.get("/accounts").json()}
        url = f"/accounts/{accounts['assets.checking']}/balance/series"
        full = admin_client.get(url, headers=_bearer(seeded)).json()
        private = admin_client.get(f"{url}?withhold=amount", headers=_bearer(seeded)).json()
        assert all(p.get("delta") is not None for p in full["points"])
        assert private["withheld"] == ["amount"]
        assert all(set(p) <= {"date", "balance"} for p in private["points"])
        assert len({p["date"] for p in private["points"]}) == len(private["points"])


class TestReferences:
    def _ref(self, seeded: dict[str, Any], client: TestClient) -> str:
        tx = seeded["tx_ids"][0]
        ref = client.get(f"/transactions/{tx}?withhold=payee", headers=_bearer(seeded)).json()
        assert ref["payee"].startswith("py_")
        return str(ref["payee"])

    def test_a_reference_filters_like_the_payee_name(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        ref = self._ref(seeded, admin_client)
        r = admin_client.get(f"/transactions?payee={ref}&withhold=payee", headers=_bearer(seeded))
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert {i["id"] for i in items} == set(seeded["tx_ids"][:2])
        assert {i["payee"] for i in items} == {ref}
        # The audit records the reference the caller sent, not the name.
        rows = admin_client.get("/audit", params={"limit": 20}).json()["items"]
        call = next(
            r
            for r in rows
            if (r.get("detail") or {}).get("path") == "/transactions"
            and "payee" in ((r.get("detail") or {}).get("query") or {})
        )
        assert ref in str(call["detail"]["query"]["payee"])
        assert "Zephyrine" not in json.dumps(call["detail"])

    def test_a_reference_names_the_payee_on_a_write(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        ref = self._ref(seeded, admin_client)
        r = admin_client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.dining",
                "amount": "-2.00",
                "date": "2026-01-02",
                "payee": ref,
                "status": "posted",
            },
            headers=_bearer(seeded),
        )
        assert r.status_code == 201, r.text
        assert admin_client.get(f"/transactions/{r.json()['id']}").json()["payee"] == (
            "Zephyrine Bakery"
        )

    def test_a_reference_in_free_text_or_unknown_is_refused(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        ref = self._ref(seeded, admin_client)
        base = {
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": "-1.00",
            "date": "2026-01-02",
            "status": "posted",
        }
        refused = admin_client.post(
            "/transactions", json={**base, "memo": f"lunch at {ref}"}, headers=_bearer(seeded)
        )
        assert refused.status_code == 422 and "cannot contain a payee reference" in refused.text
        unknown = admin_client.post(
            "/transactions", json={**base, "payee": "py_aaaaaaaaaa"}, headers=_bearer(seeded)
        )
        assert unknown.status_code == 422 and "unknown payee reference" in unknown.text


class TestPresent:
    def test_present_links_rows_for_the_signed_in_person(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        ids = seeded["tx_ids"][:2]
        r = admin_client.post(
            "/transactions/present",
            json={"transaction_ids": ids, "note": "two largest"},
            headers=_bearer(seeded),
        )
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["count"] == 2 and "/selection?" in out["url"]
        assert "note=two+largest" in out["url"]
        query = out["url"].split("?", 1)[1]
        rows = admin_client.get(f"/transactions/selection?{query}")
        assert [row["id"] for row in rows.json()] == ids
        assert (
            admin_client.get(
                f"/transactions/selection?{query}", headers=_bearer(seeded)
            ).status_code
            == 403
        )

    def test_present_refuses_an_unknown_id(
        self, seeded: dict[str, Any], admin_client: TestClient
    ) -> None:
        r = admin_client.post(
            "/transactions/present",
            json={"transaction_ids": ["00000000-0000-0000-0000-000000000000"]},
            headers=_bearer(seeded),
        )
        assert r.status_code == 422 and "unknown transaction id" in r.text


class TestAudit:
    @pytest.mark.parametrize("withhold", [ALL, None])
    def test_the_row_says_whether_privacy_was_used_or_the_answer_was_identifiable(
        self, seeded: dict[str, Any], admin_client: TestClient, withhold: str | None
    ) -> None:
        url = "/transactions" + (f"?withhold={withhold}" if withhold else "")
        assert admin_client.get(url, headers=_bearer(seeded)).status_code == 200
        rows = admin_client.get("/audit", params={"limit": 50}).json()["items"]
        row = next(
            r
            for r in rows
            if (r.get("detail") or {}).get("path") == "/transactions"
            and (r.get("detail") or {}).get("method") == "GET"
        )
        privacy = row["detail"]["privacy"]
        if withhold:
            assert row["privacy_requested"] == ["amount", "description", "payee"]
            assert row["identifiable"] == []
            assert {"amount", "description", "payee"} <= set(privacy["withheld"])
        else:
            assert row["privacy_requested"] == []
            assert {"amount", "payee"} <= set(row["identifiable"])
        filtered = admin_client.get(
            "/audit/activity",
            params={"view": "sharing", "privacy": "requested" if withhold else "identifiable"},
        ).json()["items"]
        assert any(e["action"] == "GET /transactions" for e in filtered), json.dumps(filtered)[:500]

    @pytest.mark.parametrize(
        ("group_by", "withhold"),
        [("payee", None), ("payee", "payee"), ("category", None), ("month", None)],
    )
    def test_a_spending_summary_row_names_what_its_groups_shared(
        self,
        seeded: dict[str, Any],
        admin_client: TestClient,
        group_by: str,
        withhold: str | None,
    ) -> None:
        """#939: grouped by payee, each group is a payee's name under ``key``
        and ``name``; the call row says merchant names were shared and how
        many, or references only when the call withheld payees."""
        params = {"group_by": group_by, **({"withhold": withhold} if withhold else {})}
        r = admin_client.get("/spending/summary", params=params, headers=_bearer(seeded))
        assert r.status_code == 200, r.text
        groups = r.json()["groups"]
        assert groups
        rows = admin_client.get("/audit", params={"limit": 20}).json()["items"]
        row = next(x for x in rows if (x.get("detail") or {}).get("path") == "/spending/summary")
        shared = row["detail"]["sharing"]
        units = {"payee": "payees", "category": "categories", "month": "months"}
        assert (shared["record_count"], shared["count_unit"]) == (len(groups), units[group_by])
        if group_by == "payee" and not withhold:
            assert any(g["key"] in PAYEES for g in groups), groups
            assert row["identifiable"] == ["payee"]
            assert "Merchant names" in shared["data_types"]
        elif withhold:
            assert all(g["key"].startswith("py_") for g in groups if g["key"] != "(none)")
            assert row["identifiable"] == []
            assert row["privacy_requested"] == ["payee"]
            assert "Merchant references" in shared["data_types"]
            assert "Merchant names" not in shared["data_types"]
        else:
            assert row["identifiable"] == []
            assert not {"Merchant names", "Merchant references"} & set(shared["data_types"])


def test_plaid_investment_history_on_the_inventory_carries_no_ids_or_amounts(
    seeded: dict[str, Any], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /connections/inventory`` (#688 slice 2) tells an API token which
    accounts' investment transactions wait and why, and how many share
    movements need a look, without Plaid's row, security, Item or account
    ids and without the waiting account's reported cash or any row's amount
    or text."""
    import purser.db
    from purser.feed import service
    from purser.models import Connection
    from tests import plaid_fake as fake
    from tests.test_feed_plaid_sync import map_both, new_link, set_keys

    plaid = fake.FakePlaid().standard().install(monkeypatch)
    d = today() - timedelta(days=30)
    plaid.history(
        [
            fake.inv_tx(
                "itx-rest-secret",
                "acct-ira",
                on=d,
                type_=None,
                amount="41.17",
                quantity="2",
                name="ROW CANARY TEXT",
            ),
            fake.inv_tx(
                "itx-rest-secret-2",
                "acct-401k",
                on=d,
                type_="cash",
                subtype="deposit",
                amount="-555.13",
                name="DEPOSIT CANARY TEXT",
            ),
        ]
    )
    with purser.db.get_sessionmaker()() as session:
        fake.clear_plaid(session)
        set_keys(session)
        connection = new_link(session, item_id="item-rest-secret")
        service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        map_both(session, connection)
        service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        connection_id = connection.id
    try:
        r = admin_client.get("/connections/inventory", headers=_bearer(seeded))
    finally:
        with purser.db.get_sessionmaker()() as session:
            session.get(Connection, connection_id).status = "disabled"  # type: ignore[union-attr]
            session.commit()
    assert r.status_code == 200, r.text
    entry = next(c for c in r.json() if c["provider"] == "plaid")
    accounts = [a for login in entry["logins"] for a in login["accounts"]]
    assert any(a.get("cash_difference") for a in accounts), accounts
    for secret in (
        "itx-rest-secret",
        "item-rest-secret",
        "acct-ira",
        "acct-401k",
        "CANARY",
    ):
        assert secret not in r.text, secret
    for amount in ("41.17", "555.13", "12345.67"):
        assert _amount_at(r.text, amount) < 0, amount


def test_no_read_route_gives_a_token_a_plaid_mask_or_account_id(
    seeded: dict[str, Any], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Plaid link whose accounts have awkward masks (two digits, a letter,
    empty, very long, two accounts sharing a name; #961). The agent's token
    asks for the mapping plan and applies it, then calls every read route
    that takes no id: no answer holds a mask (as a name suffix, in a ledger
    name or path, under a mask key), a Plaid account id or the Item id. What
    the mapping wrote to the audit log holds no mask either."""
    import purser.db
    from purser.models import AuditLog

    with purser.db.get_sessionmaker()() as session:
        _connection_id, item_id = plaid_fake.seed_awkward_link(session, monkeypatch)
    try:
        headers = _bearer(seeded)
        plan = admin_client.post("/connections/map-accounts", json={}, headers=headers)
        assert plan.status_code == 200, plan.text
        # This link's accounts (connections other tests left behind outlive
        # reset_db): both standard ones and every awkward one wait.
        lines = [
            {"ref": line["ref"]}
            for line in plan.json()["plan"]
            if line["action"] == "map" and line["institution"] == plaid_fake.INSTITUTION
        ]
        assert len(lines) == 2 + len(plaid_fake.AWKWARD_ACCOUNTS), plan.text
        applied = admin_client.post(
            "/connections/map-accounts", json={"accounts": lines}, headers=headers
        )
        assert applied.status_code == 200, applied.text
        answers = [plan, applied]
        routes = sorted(
            r.path for r in _read_routes(admin_client) if "GET" in r.methods and "{" not in r.path
        )
        assert len(routes) >= 30, routes
        for path in routes:
            answers.append(admin_client.get(path, headers=headers))
        leaks = [
            (r.request.url.path, found)
            for r in answers
            if (found := plaid_fake.mask_leaks(r.text, item_id=item_id))
        ]
        assert not leaks, leaks
        # The walk reached the Plaid accounts, under their own names.
        inventory = admin_client.get("/connections/inventory", headers=headers).json()
        names = {a["name"] for c in inventory for login in c["logins"] for a in login["accounts"]}
        assert {name for _, name, _ in plaid_fake.AWKWARD_ACCOUNTS} <= names, names
        accounts = admin_client.get("/accounts", headers=headers).text
        assert "Canary Rollover" in accounts and "assets.canary_rollover" in accounts
        with purser.db.get_sessionmaker()() as session:
            columns = [c.key for c in AuditLog.__mapper__.column_attrs]
            stored = json.dumps(
                [
                    {key: getattr(row, key) for key in columns}
                    for row in session.execute(select(AuditLog)).scalars()
                ],
                default=str,
            )
        assert plaid_fake.mask_leaks(stored, ids=False) == []
    finally:
        with purser.db.get_sessionmaker()() as session:
            plaid_fake.clear_plaid(session)


def test_a_write_only_token_reads_no_ledger_row_through_an_import(
    seeded: dict[str, Any], admin_client: TestClient
) -> None:
    """The QIF and CSV commits need only ``write``, and a write-only token
    may not see what the ledger holds (§7.2, #1006). A file of one-leg rows
    that guess the seeded amounts, linked to the account that holds them, is
    answered without a seeded row's id, date or amount, for QIF and CSV
    alike; the agent's token, which holds ``read``, gets the candidates, so
    the walk reaches them."""
    from tests.test_qif import _seed_feed_flat

    feed_day = today() - timedelta(days=2)
    _seed_feed_flat(
        account_path="assets.checking",
        when=feed_day,
        tag="1006-privacy",
        amount="777.31",
        description="CANARY-DESC-WRITE-ONLY",
    )
    writer = admin_client.post("/tokens", json={"name": "writer", "scopes": ["write"]}).json()
    headers = {"Authorization": f"Bearer {writer['token']}"}
    assert admin_client.get("/transactions", headers=headers).status_code == 403
    guesses = ["777.31", *(a.lstrip("-") for a in SINGLE_AMOUNTS)]
    secrets = [str(i) for i in seeded["tx_ids"]]
    day = feed_day - timedelta(days=9)  # outside the window the import pairs in

    def qif(when: Any) -> str:
        rows = "".join(
            f"D{when.month}/{when.day}/{when.year}\nT-{a}\nPGuess\nL[Checking]\n^\n"
            for a in guesses
        )
        return "!Account\nNCard\nTCCard\n^\n!Type:CCard\n" + rows

    def csv(when: Any) -> str:
        rows = "".join(f"{when.isoformat()},Guess,-{a},[Checking],Card\n" for a in guesses)
        return "Date,Payee,Amount,Category,Account\n" + rows

    body = {
        "account_map": {"Card": "liabilities.card", "Checking": "assets.checking"},
        "account_options": {"Checking": {"cutoff": (today() - timedelta(days=90)).isoformat()}},
    }
    for route, content in (("/import/qif", qif(day)), ("/import/csv", csv(day + timedelta(1)))):
        resp = admin_client.post(route, json={**body, "content": content}, headers=headers)
        assert resp.status_code == 200, resp.text
        unpaired = resp.json()["transfers_unpaired"]
        assert unpaired["candidates_withheld"] is True
        assert unpaired["count"] >= 1
        assert all(r["candidate"] is None for r in unpaired["rows"])
        assert all(r["confirm_transfer"] is None for r in unpaired["rows"])
        assert feed_day.isoformat() not in resp.text
        assert not [s for s in secrets if s in resp.text]
    shown = admin_client.post(
        "/import/qif",
        json={**body, "content": qif(day - timedelta(1))},
        headers=_bearer(seeded),
    )
    assert shown.status_code == 200, shown.text
    unpaired = shown.json()["transfers_unpaired"]
    assert unpaired["candidates_withheld"] is False
    assert [r["candidate"]["date"] for r in unpaired["rows"] if r["candidate"]], unpaired
