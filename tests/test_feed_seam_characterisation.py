"""Before/after characterisation of the bank-feed import (issue #688).

The provider seam (slice 1a) moved SimpleFIN's specifics behind a provider
module and made every reader take a fetch's account set from
``envelope.load``. It promises no behaviour change. This test holds it to
that: it imports a fixed set of synthetic SimpleFIN payloads (a v1 and two
v2 envelopes, pendings that post with and without a new identity, a
re-described row, a masked reference, a zero-amount marker, a row before
``feed_start``, holdings, an inverted card feed, an auto-linked card
payment, a posted row the bank re-sends with its sign flipped, a gap window,
a mapping re-import and a replay of the whole archive), runs the drift check, the feed
health check and the brokerage true-up after each sync, reads the
connection back through every feed reader, and compares all of it with
``tests/fixtures/feed_seam_characterisation.json``.

That fixture was written by this test against main's code, without the seam
(``PURSER_REGEN_FEED_SEAM_FIXTURE=1`` in a worktree of main; the commit that
adds it names main's commit), so the comparison is main's output against the
refactor's, not the refactor against itself. Regenerate it only from main's
code, for behaviour that genuinely changed on main, never to make a failing
comparison pass.

``content_hash`` is compared row by row, and every fetched row's identity
is listed separately (``row_identities``): identity is what the bank sent,
and a changed recipe would re-import every user's history as duplicates.

Dates are fixed (June 2026) and the clock is pinned to each fetch's day, so
the output does not depend on when the suite runs. Ids and database
timestamps are replaced by stable labels.
"""

import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, audit, clock, crypto, db, ledger, starting_balance
from purser.admin import feed_repair
from purser.core import ledger as core
from purser.feed import drift, health, importer, inventory, proposals, service, snapshot, trueup
from purser.models import (
    Account,
    BrokerageTrueUp,
    Connection,
    Event,
    HoldingsSnapshot,
    Payee,
    RawFetch,
    Transaction,
)
from tests.conftest import PinnedClock

FIXTURE = Path(__file__).parent / "fixtures" / "feed_seam_characterisation.json"
REGENERATE = os.environ.get("PURSER_REGEN_FEED_SEAM_FIXTURE") == "1"

CONN = "SEAM-CONN-1"
# Names unique to this test: proposals look for twins across every
# connection, and connections are not reset between tests.
INSTITUTION = "Seam Example Bank"


def _at(month: int, day: int, hour: int = 14) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=UTC)


def _epoch(month: int, day: int, hour: int = 12) -> int:
    return int(_at(month, day, hour).timestamp())


def _tx(
    month: int, day: int, amount: str, description: str, *, pending: bool = False, **extra: Any
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": f"sf-{month}-{day}-{description}-{amount}",  # never trusted: unstable
        "posted": _epoch(month, day) if not pending else 0,
        "transacted_at": _epoch(month, day),
        "amount": amount,
        "description": description,
        **extra,
    }
    if pending:
        row["pending"] = True
    return row


def _account(
    external_id: str,
    name: str,
    *,
    balance: str,
    on: tuple[int, int] | None,
    transactions: list[dict[str, Any]],
    holdings: list[dict[str, Any]] | None = None,
    v2: bool,
    available: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": external_id,
        "name": name,
        "currency": "USD",
        "balance": balance,
        "transactions": transactions,
    }
    if on is not None:
        out["balance-date"] = _epoch(*on, hour=13)
    if available is not None:
        out["available-balance"] = available
    if holdings is not None:
        out["holdings"] = holdings
    if v2:
        out["conn_id"] = CONN
    else:
        out["org"] = {"name": INSTITUTION, "domain": "bank.example.com", "id": "seam-org"}
    return out


def _v1(accounts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"errors": [], "accounts": accounts}


def _v2(accounts: list[dict[str, Any]], errlist: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "errlist": errlist,
        "connections": [
            {
                "conn_id": CONN,
                "name": INSTITUTION,
                "org_id": "seam-org",
                "org_url": "https://bank.example.com",
            }
        ],
        "accounts": accounts,
    }


def _holdings(aaax: str, bbbx: str) -> list[dict[str, Any]]:
    return [
        {
            "id": "h-aaax",
            "symbol": "AAAX",
            "description": "Example Total Market Fund",
            "shares": "10",
            "market_value": aaax,
            "cost_basis": "3500.00",
        },
        {"id": "h-bbbx", "symbol": "BBBX", "shares": "5", "market_value": bbbx},
    ]


# The fetches, oldest first: (label, fetched_at, payload).
def _fetches() -> list[tuple[str, datetime, dict[str, Any]]]:
    f1 = _v1(
        [
            _account(
                "SEAM-CHK",
                "Seam Everyday Checking",
                balance="2410.00",
                available="2300.00",
                on=(6, 10),
                v2=False,
                transactions=[
                    _tx(6, 2, "-4.50", "SEAM COFFEE HOUSE", payee="Seam Coffee"),
                    _tx(6, 3, "-12.00", "SEAM PARKING LOT"),
                    _tx(6, 3, "-12.00", "SEAM PARKING LOT"),  # occurrence 2 (#275)
                    _tx(6, 5, "1500.00", "SEAM EMPLOYER PAYROLL"),
                    _tx(6, 8, "-20.00", "SEAM MARKET", pending=True),
                    _tx(6, 9, "-35.00", "SEAM FUEL PENDING", pending=True),
                    _tx(6, 6, "0.00", "SEAM ZERO MARKER"),
                    _tx(6, 7, "-60.00", "SEAM UTILITY REF 884213"),
                    # The card's payment from checking: auto-linked (DESIGN §5).
                    _tx(6, 6, "-200.00", "SEAM CARD AUTOPAY"),
                    _tx(3, 28, "-9.99", "SEAM OLD ROW"),  # before feed_start
                ],
            ),
            _account(
                "SEAM-CARD",
                "Seam Rewards Card",
                balance="-155.00",
                on=(6, 10),
                v2=False,
                transactions=[  # the bank's signs are inverted (feed_invert)
                    _tx(6, 4, "45.00", "SEAM BOOKSTORE"),
                    _tx(6, 6, "-200.00", "SEAM CARD PAYMENT THANK YOU"),
                ],
            ),
            _account(
                "SEAM-BRK",
                "Seam Brokerage",
                balance="5250.00",
                on=(6, 10),
                v2=False,
                holdings=_holdings("4000.00", "1000.00"),
                transactions=[_tx(6, 1, "250.00", "SEAM BROKER DEPOSIT")],
            ),
            _account(
                "SEAM-LOAN",
                "Seam Home Loan",
                balance="-150000.00",
                on=(6, 10),
                v2=False,
                transactions=[],
            ),
            _account(
                "SEAM-SAV",
                "Seam Reserve Savings",
                balance="800.00",
                on=(6, 10),
                v2=False,
                transactions=[],  # mapped later: nothing before the map is missed
            ),
        ]
    )
    f2 = _v2(
        [
            _account(
                "SEAM-CHK",
                "Seam Everyday Checking",
                balance="2302.25",
                available="2302.25",
                on=(6, 15),
                v2=True,
                transactions=[
                    _tx(6, 8, "-20.00", "SEAM MARKET"),  # posted unchanged (#282)
                    _tx(6, 10, "-35.00", "SEAM FUEL 0042"),  # successor of the pending
                    _tx(6, 7, "-60.00", "SEAM UTILITY REF XXXX13"),  # masked (#171)
                    _tx(6, 14, "-18.25", "SEAM DELI", pending=True),
                    _tx(6, 9, "-4.50", "SEAM COFFEE HOUSE", payee="Seam Coffee"),
                ],
            ),
            _account(
                "SEAM-CARD",
                "Seam Rewards Card",
                balance="-125.00",
                on=(6, 15),
                v2=True,
                transactions=[
                    _tx(6, 4, "45.00", "SEAM BOOKSTORE"),
                    _tx(6, 12, "30.00", "SEAM CAFE"),
                ],
            ),
            _account(
                "SEAM-BRK",
                "Seam Brokerage",
                balance="5600.00",
                on=(6, 15),
                v2=True,
                holdings=_holdings("4000.00", "1000.00"),
                # A deposit whose buy row the broker never sent: the true-up.
                transactions=[_tx(6, 12, "500.00", "SEAM BROKER DEPOSIT")],
            ),
            _account(
                "SEAM-LOAN",
                "Seam Home Loan",
                balance="-149500.00",
                on=(6, 15),
                v2=True,
                transactions=[],
            ),
            _account(
                "SEAM-SAV",
                "Seam Reserve Savings",
                balance="812.50",
                on=(6, 15),
                v2=True,
                transactions=[_tx(6, 11, "12.50", "SEAM INTEREST")],
            ),
        ],
        errlist=[{"code": "gen.api", "msg": "Requested date range is long"}],
    )
    # An older window (a backfill page): never reconciles live pendings.
    f3 = _v2(
        [
            _account(
                "SEAM-CHK",
                "Seam Everyday Checking",
                balance="2302.25",
                on=(6, 15),
                v2=True,
                transactions=[
                    _tx(5, 15, "-75.00", "SEAM HARDWARE"),
                    _tx(5, 20, "-75.00", "SEAM HARDWARE"),
                    _tx(6, 2, "-4.50", "SEAM COFFEE HOUSE", payee="Seam Coffee"),
                ],
            )
        ],
        errlist=[],
    )
    f4 = _v2(
        [
            _account(
                "SEAM-CHK",
                "Seam Everyday Checking",
                balance="2283.75",
                on=(6, 25),
                v2=True,
                transactions=[
                    # The bank re-described the payroll row (#331, decision 74).
                    _tx(6, 5, "1500.00", "SEAM EMPLOYER PAYROLL DIRECT DEP"),
                    _tx(6, 14, "-18.25", "SEAM DELI"),  # the pending posts unchanged
                    _tx(6, 20, "-0.25", "SEAM BANK FEE"),
                ],
            ),
            _account(
                "SEAM-CARD",
                "Seam Rewards Card",
                balance="117.75",
                on=(6, 25),
                v2=True,
                transactions=[
                    # The bank changed its sign convention and re-sends a
                    # posted row flipped (#638, decision 165): skipped.
                    _tx(6, 4, "-45.00", "SEAM BOOKSTORE"),
                    _tx(6, 21, "-12.75", "SEAM NEWSSTAND"),
                ],
            ),
            _account(
                "SEAM-BRK",
                "Seam Brokerage",
                balance="5700.00",
                on=(6, 25),
                v2=True,
                holdings=_holdings("4100.00", "1000.00"),
                transactions=[],
            ),
        ],
        errlist=[
            {
                "code": "con.auth",
                "msg": "Seam Example Bank needs you to sign in again",
                "conn_id": CONN,
            }
        ],
    )
    return [
        ("f1_v1", _at(6, 10), f1),
        ("f2_v2", _at(6, 15), f2),
        ("f3_gap", _at(6, 16), f3),
        ("f4_v2", _at(6, 25), f4),
    ]


# --------------------------------------------------------------------------
# Labels: ids and database timestamps are not stable across runs
# --------------------------------------------------------------------------


class Labels:
    def __init__(self) -> None:
        self.names: dict[str, str] = {}

    def add(self, value: uuid.UUID | str, label: str) -> None:
        self.names[str(value)] = label

    def of(self, value: object) -> str:
        key = str(value)
        if key not in self.names:
            self.names[key] = f"uuid#{len(self.names)}"
        return self.names[key]


UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
VOLATILE_KEYS = frozenset({"created_at", "at", "fetches_today", "last_fetch_at"})


def _plain(value: Any, labels: Labels) -> Any:
    """JSON-ready, with every id replaced by its label."""
    if isinstance(value, dict):
        plain = {
            _plain(str(k), labels): _plain(v, labels)
            for k, v in value.items()
            if str(k) not in VOLATILE_KEYS
        }
        if isinstance(plain.get("pair_key"), str):  # two ids in id order: random
            plain["pair_key"] = ":".join(sorted(plain["pair_key"].split(":")))
        return dict(sorted(plain.items()))
    if isinstance(value, list | tuple):
        return [_plain(v, labels) for v in value]
    if isinstance(value, uuid.UUID):
        return labels.of(value)
    if isinstance(value, str):
        if value in labels.names:  # a keyed hash or reference (per database)
            return labels.names[value]
        # Ids inside text too (a transfer's ``pair_key`` is "<id>:<id>").
        return UUID_TEXT.sub(lambda m: labels.of(m.group()), value)
    if isinstance(value, Decimal):
        return f"Decimal:{value}"
    if isinstance(value, datetime | date):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump(), labels)
    if hasattr(value, "as_dict"):
        return _plain(value.as_dict(), labels)
    return value


# --------------------------------------------------------------------------
# The scenario
# --------------------------------------------------------------------------


def _setup(session: Session, labels: Labels) -> Connection:
    connection = Connection(provider="simplefin", access_url_enc=crypto.encrypt("https://x"))
    session.add(connection)
    session.flush()
    labels.add(connection.id, "connection")

    def make(name: str, type_: str, path: str, external_id: str) -> Account:
        account = ledger.create_account(
            session,
            name=name,
            type_=type_,
            path=path,
            external_id=external_id,
            connection_id=connection.id,
            actor_token_id=None,
        )
        labels.add(account.id, f"account:{path}")
        return account

    checking = make("Seam Everyday Checking", "checking", "assets.seam_checking", "SEAM-CHK")
    checking.feed_start = date(2026, 4, 1)
    card = make("Seam Rewards Card", "credit_card", "liabilities.seam_card", "SEAM-CARD")
    card.feed_invert = True
    make("Seam Brokerage", "brokerage", "assets.seam_brokerage", "SEAM-BRK")
    make("Seam Home Loan", "loan", "liabilities.seam_loan", "SEAM-LOAN")
    session.flush()
    return connection


def _archive(
    session: Session, connection: Connection, fetched_at: datetime, payload: dict[str, Any]
) -> RawFetch:
    """What ``service._archive_payload`` stores, at a fixed ``fetched_at``."""
    canonical = json.dumps(payload, sort_keys=True)
    raw = RawFetch(
        connection_id=connection.id,
        fetched_at=fetched_at,
        content_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        payload_enc=crypto.encrypt(canonical),
    )
    session.add(raw)
    session.flush()
    return raw


def _sync_like(
    session: Session,
    connection: Connection,
    raw: RawFetch,
    payload: dict[str, Any],
    *,
    window_start: date,
    overlap_start: date,
) -> dict[str, Any]:
    """``service.sync_connection`` after its fetch, in its order: import,
    drift check, feed health, true-up, starting balances, the sync's audit
    row (the drift and health history the next sync reads)."""
    stats = importer.import_fetch(
        session, raw, window_start=window_start, tail_before=overlap_start
    )
    stale_days = appsettings.effective().feed_stale_days
    drift_obs = drift.check_after_sync(
        session, connection=connection, payload=payload, raw_fetch=raw
    )
    feed_health = health.check_after_sync(
        session,
        connection=connection,
        payload=payload,
        raw_fetch=raw,
        today=clock.ledger_today(),
        stale_days=stale_days,
        window_start=window_start,
    )
    true_ups = trueup.run_after_sync(
        session, connection=connection, payload=payload, raw_fetch=raw, stale_days=stale_days
    )
    reseated = starting_balance.reseat_all(session, connection_id=connection.id)
    audit.record(
        session,
        actor_token_id=None,
        action="connection.sync",
        entity_type="connection",
        entity_id=connection.id,
        after={
            "raw_fetch_id": str(raw.id),
            "balance_drift": drift_obs,
            health.BLOCK_KEY: feed_health,
        },
    )
    return {
        "import": stats,
        "drift": drift_obs,
        "health": feed_health,
        "true_ups": true_ups,
        "starting_balances": reseated,
    }


def _ledger(session: Session, labels: Labels) -> list[dict[str, Any]]:
    """Every transaction with its postings, in a content order (ids are
    random and created_at is one instant per database transaction)."""
    paths = {a.id: a.path for a in session.execute(select(Account)).scalars()}
    payees = {p.id: p.name for p in session.execute(select(Payee)).scalars()}
    rows = []
    for tx in session.execute(select(Transaction)).scalars():
        postings = sorted(
            (paths[p.account_id], str(p.amount), p.currency, p.memo) for p in tx.postings
        )
        rows.append((tx, postings))

    def order(item: tuple[Transaction, list[Any]]) -> tuple[Any, ...]:
        tx, postings = item
        # The identity's label, not the keyed hash: the key is per database.
        identity = labels.names.get(tx.content_hash or "", tx.content_hash or "")
        return (tx.date, tx.description or "", tx.status, identity, str(postings))

    rows.sort(key=order)
    for n, (tx, _) in enumerate(rows):
        labels.add(tx.id, f"tx#{n}")
    return [
        {
            "label": labels.of(tx.id),
            "date": tx.date,
            "status": tx.status,
            "origin": tx.origin,
            "payee": payees.get(tx.payee_id) if tx.payee_id else None,
            "description": tx.description,
            "content_hash": tx.content_hash,
            "source_fetch": labels.of(tx.source_fetch_id) if tx.source_fetch_id else None,
            "superseded_by": labels.of(tx.superseded_by) if tx.superseded_by else None,
            "reverses": labels.of(tx.reverses_id) if tx.reverses_id else None,
            "postings": postings,
        }
        for tx, postings in rows
    ]


def _holdings_rows(session: Session) -> list[dict[str, Any]]:
    paths = {a.id: a.path for a in session.execute(select(Account)).scalars()}
    rows = session.execute(select(HoldingsSnapshot)).scalars()
    return sorted(
        (
            {
                "account": paths[h.account_id],
                "as_of": h.as_of.isoformat(),
                "symbol": h.symbol,
                "quantity": str(h.quantity) if h.quantity is not None else None,
                "cost_basis": str(h.cost_basis) if h.cost_basis is not None else None,
                "market_value": str(h.market_value) if h.market_value is not None else None,
                "source": h.source,
            }
            for h in rows
        ),
        key=lambda r: (r["account"], r["as_of"], r["symbol"], r["source"]),
    )


def _true_up_rows(session: Session, labels: Labels) -> list[list[str]]:
    paths = {a.id: a.path for a in session.execute(select(Account)).scalars()}
    return sorted(
        [paths[t.account_id], labels.of(t.raw_fetch_id), labels.of(t.transaction_id)]
        for t in session.execute(select(BrokerageTrueUp)).scalars()
    )


def _events(session: Session, labels: Labels) -> list[Any]:
    found = [
        _plain({"type": e.type, "entity": e.entity_id, "payload": e.payload}, labels)
        for e in session.execute(select(Event)).scalars()
    ]
    return sorted(found, key=lambda e: json.dumps(e, sort_keys=True))


def _readers(session: Session, connection: Connection) -> dict[str, Any]:
    """The connection read back through every reader of an archived fetch."""
    checking = session.execute(
        select(Account).where(Account.path == "assets.seam_checking")
    ).scalar_one()
    stale_days = appsettings.effective().feed_stale_days
    return {
        "discover_accounts": service.discover_accounts(session, connection.id),
        "proposal_for_unmapped": proposals.proposal_for(session, connection.id, "SEAM-SAV"),
        "current_feed": proposals.current_feed(session, checking),
        "inventory": inventory._connection_entry(
            session, connection, redact=False, today=clock.ledger_today(), stale_days=stale_days
        ),
        "inventory_redacted": inventory._connection_entry(
            session, connection, redact=True, today=clock.ledger_today(), stale_days=stale_days
        ),
        "bank_snapshot": snapshot.account_snapshot(session, checking),
        "connection_health": [
            entry for entry in service.connection_health(session) if entry["id"] == connection.id
        ],
    }


def _row_identities(fetches: list[tuple[str, datetime, dict[str, Any]]]) -> dict[str, Any]:
    """Every fetched row's stored identity, per fetch and account."""
    return {
        label: {
            str(sf_account["id"]): importer._row_hashes(sf_account)
            for sf_account in payload["accounts"]
        }
        for label, _, payload in fetches
    }


def _proposal(value: Any) -> Any:
    if value is None:
        return None
    return {k: getattr(value, k) for k in sorted(vars(value)) if not k.startswith("_")}


def _v1_identities(sf_account: dict[str, Any]) -> list[str]:
    """The key-independent identity (DESIGN §7.1, decision 68) of every row,
    computed here from the recipe itself: the stored ``content_hash`` is its
    keyed form, and the key is random per database."""
    external_id = str(sf_account["id"])

    def identity(row: dict[str, Any], occurrence: int = 1) -> str:
        when = datetime.fromtimestamp(
            int(row.get("posted") or row.get("transacted_at") or 0), tz=UTC
        )
        return core.content_hash(
            external_account_id=external_id,
            date=when.date(),
            amount=Decimal(str(row["amount"])),
            description=str(row.get("description") or ""),
            occurrence=occurrence,
        )

    rows = sf_account.get("transactions", [])
    firsts = [identity(row) for row in rows]
    return [
        first if n == 1 else identity(row, n)
        for row, first, n in zip(rows, firsts, core.occurrence_ordinals(firsts), strict=True)
    ]


def _register_identities(
    labels: Labels, connection: Connection, fetches: list[tuple[str, datetime, dict[str, Any]]]
) -> None:
    """Label every keyed hash and feed-account reference by what it is
    derived from, so the fixture holds no per-database value: a stored hash
    that is not the keyed form of the recipe's identity stays raw and fails
    the comparison."""
    for _, _, payload in fetches:
        for sf_account in payload["accounts"]:
            external_id = str(sf_account["id"])
            labels.add(crypto.feed_account_ref(connection.id, external_id), f"ref:{external_id}")
            for v1 in _v1_identities(sf_account):
                labels.add(crypto.keyed_hash(v1), f"identity:{v1}")


def run_scenario(pinned_clock: PinnedClock) -> dict[str, Any]:
    labels = Labels()
    out: dict[str, Any] = {"steps": {}}
    fetches = _fetches()
    with db.get_sessionmaker()() as session:
        connection = _setup(session, labels)
        _register_identities(labels, connection, fetches)
        session.commit()
        windows = {
            # label: (window_start, overlap_start); None = a gap/backfill page
            "f1_v1": (date(2026, 5, 20), date(2026, 5, 20)),
            "f2_v2": (date(2026, 6, 3), date(2026, 6, 8)),
            "f3_gap": None,
            "f4_v2": (date(2026, 6, 1), date(2026, 6, 18)),
        }
        for label, fetched_at, payload in fetches:
            pinned_clock.set(fetched_at)
            raw = _archive(session, connection, fetched_at, payload)
            labels.add(raw.id, f"fetch:{label}")
            window = windows[label]
            if window is None:
                step: dict[str, Any] = {
                    "import": importer.import_fetch(session, raw, window_start=None)
                }
            else:
                step = _sync_like(
                    session,
                    connection,
                    raw,
                    payload,
                    window_start=window[0],
                    overlap_start=window[1],
                )
            session.commit()
            if label == "f2_v2":
                # Map the savings account after the fact: the archive is
                # re-imported for it.
                def verify(
                    request: httpx.Request, account_set: dict[str, Any] = payload
                ) -> httpx.Response:
                    assert request.url.params["balances-only"] == "1"
                    return httpx.Response(200, json={**account_set, "errlist": []})

                with httpx.Client(transport=httpx.MockTransport(verify)) as client:
                    mapped = service.map_account(
                        session,
                        connection_id=connection.id,
                        external_id="SEAM-SAV",
                        create={
                            "name": "Seam Reserve Savings",
                            "type": "savings",
                            "path": "assets.seam_savings",
                        },
                        starting_balance=True,
                        actor_token_id=None,
                        client=client,
                    )
                labels.add(mapped.id, "account:assets.seam_savings")
                session.commit()
                step["mapped"] = mapped.path
            out["steps"][label] = step

        pinned_clock.set(_at(6, 26))
        ledger_before = _ledger(session, labels)
        out["ledger"] = ledger_before
        out["holdings"] = _holdings_rows(session)
        out["brokerage_true_ups"] = _true_up_rows(session, labels)
        out["events"] = _events(session, labels)
        readers = _readers(session, connection)
        readers["proposal_for_unmapped"] = _proposal(readers["proposal_for_unmapped"])
        out["readers"] = readers

        # Replay the whole archive (decision 45): the ledger is reproduced
        # exactly, nothing is added.
        _, fetch_ids = feed_repair.replay_plan(session, str(connection.id), None)
        out["replay"] = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        out["ledger_after_replay_matches"] = _ledger(session, labels) == ledger_before
        out["holdings_after_replay"] = _holdings_rows(session)
    out["row_identities"] = _row_identities(fetches)
    return _plain(out, labels)


@pytest.fixture
def scenario(clean_db: None, pinned_clock: PinnedClock) -> Iterator[dict[str, Any]]:
    yield run_scenario(pinned_clock)


def _differences(expected: Any, actual: Any, where: str = "$") -> Iterator[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in actual:
                yield f"{where}.{key}: missing"
            elif key not in expected:
                yield f"{where}.{key}: unexpected {actual[key]!r}"
            else:
                yield from _differences(expected[key], actual[key], f"{where}.{key}")
    elif isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for n, (e, a) in enumerate(zip(expected, actual, strict=True)):
            yield from _differences(e, a, f"{where}[{n}]")
    elif expected != actual:
        yield f"{where}: expected {expected!r}, got {actual!r}"


def test_feed_import_matches_main_byte_for_byte(scenario: dict[str, Any]) -> None:
    rendered = json.dumps(scenario, indent=1, sort_keys=True) + "\n"
    if REGENERATE:
        FIXTURE.write_text(rendered)
        pytest.skip(f"wrote {FIXTURE.name}; commit it")
    expected = json.loads(FIXTURE.read_text())
    differences = list(_differences(expected, json.loads(rendered)))
    assert not differences, "\n".join(differences[:40])
    assert FIXTURE.read_text() == rendered  # byte for byte, key order included


def test_the_scenario_exercises_what_it_claims(scenario: dict[str, Any]) -> None:
    """Guards the fixture against a scenario that silently stopped covering
    a case: each feature named in the docstring shows in the output."""
    steps = scenario["steps"]
    first, second = steps["f1_v1"]["import"], steps["f2_v2"]["import"]
    assert first["skipped_zero_amount"] == 1
    assert first["skipped_before_feed_start"] == 1
    assert second["skipped_masked_duplicate"] == 1
    assert second["voided_pendings"] == 2  # identity moved (#282) + vanished with successor
    assert steps["f3_gap"]["import"]["imported"] == 2
    assert steps["f4_v2"]["import"]["skipped_redescribed"] == 1
    assert steps["f4_v2"]["import"]["skipped_sign_changed"] == 1
    assert steps["f1_v1"]["import"]["transfers_auto_linked"] == 1
    assert steps["f2_v2"]["mapped"] == "assets.seam_savings"
    assert any(t["status"] == trueup.ADJUSTED for t in steps["f2_v2"]["true_ups"])
    assert scenario["holdings"]
    # The loan's reported balance moves it by a row (decision 190).
    assert any(
        e["type"] == "asset.value_changed" and e["payload"]["path"] == "liabilities.seam_loan"
        for e in scenario["events"]
    )
    assert scenario["ledger_after_replay_matches"] is True
    assert scenario["replay"]["imported"] == 0
    assert scenario["holdings_after_replay"] == scenario["holdings"]
    # Every stored identity is the keyed form of the recipe's (DESIGN §7.1).
    stored = [row["content_hash"] for row in scenario["ledger"] if row["content_hash"]]
    assert stored and all(h.startswith("identity:") for h in stored)
    hashes = scenario["row_identities"]["f1_v1"]["SEAM-CHK"]
    assert hashes[1] != hashes[2]  # two identical rows, two identities (#275)


def test_the_fixture_was_not_written_by_a_float(scenario: dict[str, Any]) -> None:
    """Money in the fixture is decimal text, never a JSON number."""

    def walk(value: Any) -> Iterator[Any]:
        if isinstance(value, dict):
            for v in value.values():
                yield from walk(v)
        elif isinstance(value, list):
            for v in value:
                yield from walk(v)
        else:
            yield value

    assert not any(isinstance(v, float) for v in walk(json.loads(FIXTURE.read_text())))
