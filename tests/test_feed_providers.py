"""The bank-feed provider seam (issue #688 slice 1a, decision 169): one
reader of archived fetches, dispatching on ``raw_fetches.source``, and
SimpleFIN behind the provider protocol. Synthetic data only."""

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from purser import crypto
from purser.feed import envelope, importer, providers
from purser.feed.providers import simplefin as simplefin_provider
from purser.models import Connection, RawFetch

ROOT = Path(__file__).resolve().parent.parent / "purser"


def _feed_fetch(session: Session, payload: dict[str, Any]) -> RawFetch:
    connection = Connection(provider="simplefin")
    session.add(connection)
    session.flush()
    canonical = json.dumps(payload, sort_keys=True)
    raw = RawFetch(
        connection_id=connection.id,
        content_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        payload_enc=crypto.encrypt(canonical),
    )
    session.add(raw)
    session.flush()
    return raw


def test_load_reads_a_feed_fetch_through_its_provider(clean_db: None, db_session: Session) -> None:
    payload = {"errlist": [], "connections": [], "accounts": [{"id": "EX-1", "balance": "1.00"}]}
    raw = _feed_fetch(db_session, payload)
    assert raw.source == simplefin_provider.NAME
    assert envelope.load(raw) == payload  # SimpleFIN's account set is its AccountSet


def test_load_refuses_a_fetch_no_provider_made(clean_db: None, db_session: Session) -> None:
    upload = RawFetch(
        source="qif",
        content_hash=uuid.uuid4().hex,
        payload_enc=crypto.encrypt("!Type:Bank\n"),
    )
    db_session.add(upload)
    db_session.flush()
    with pytest.raises(providers.UnknownProvider, match="'qif' is not a bank-feed provider"):
        envelope.load(upload)


def test_simplefin_satisfies_the_protocol() -> None:
    provider: providers.Provider = providers.get("simplefin")
    assert provider is simplefin_provider.PROVIDER
    assert provider.error.__name__ == "SimpleFinError"
    payload: dict[str, Any] = {"errors": [], "accounts": []}
    assert provider.account_set(payload) is payload
    assert providers.get("plaid").name == "plaid"  # slice 1b (#688)
    with pytest.raises(providers.UnknownProvider):
        providers.get("quicken")  # a manual import, never a feed


def test_the_importer_takes_identity_from_the_provider(migrated_engine: Engine) -> None:
    # Identities are keyed hashes, whose key lives in the database (#1097).
    account = {
        "id": "EX-1",
        "transactions": [
            {"posted": 1780000000, "amount": "-5.00", "description": "EXAMPLE SHOP"},
            {"posted": 1780000000, "amount": "-5.00", "description": "EXAMPLE SHOP"},
        ],
    }
    assert importer._row_hashes(account) == simplefin_provider.row_identities(account)


# A read of a fetch's ciphertext: the attribute read anywhere but on the left
# of a plain assignment (``==`` is a read). The events table has its own
# ``payload_enc`` column, excluded by its two literal spellings only: the ORM
# column, and its quoted name in the Security page's list (#1598).
_FETCH_READ = re.compile(r"(?<!raw_fetches)\.payload_enc\b(?!\s*=[^=])")
_EVENTS_COLUMN = ("Event.__table__.c.payload_enc", '"events.payload_enc"')
# A manual upload (qif/csv) is not a feed fetch and is read with
# ``crypto.decrypt`` (models.RawFetch): such a line says so with this marker.
MANUAL_UPLOAD_MARKER = "# not a feed fetch:"


def _reads_a_fetch(line: str) -> bool:
    if MANUAL_UPLOAD_MARKER in line:
        return False
    for spelling in _EVENTS_COLUMN:
        line = line.replace(spelling, "")
    return bool(_FETCH_READ.search(line))


@pytest.mark.parametrize(
    "line",
    [
        "payload = crypto.decrypt_json(raw.payload_enc)",
        "enc = raw.payload_enc",
        "select(RawFetch.payload_enc)",
        "text = crypto.decrypt(raw.payload_enc)",
        "column = RawFetch.__table__.c.payload_enc",
        "if raw.payload_enc == other.payload_enc:",
        "enc = events.payload_enc",
        "payload = crypto.decrypt_json(bytes(fetch.payload_enc))",
    ],
)
def test_the_scan_catches_a_fetch_read(line: str) -> None:
    assert _reads_a_fetch(line)


@pytest.mark.parametrize(
    "line",
    [
        "payload_enc=crypto.encrypt(canonical),",
        "raw.payload_enc = token",
        '("raw_fetches", "payload_enc"),',
        '"every answer from your bank feed": ("raw_fetches.payload_enc",),',
        '"the content of events": ("events.payload_enc",),',
        '_RAW = type_coerce(Event.__table__.c.payload_enc, LargeBinary).label("payload_raw")',
        "text = crypto.decrypt(raw.payload_enc)  # not a feed fetch: a qif/csv upload",
    ],
)
def test_the_scan_allows_what_is_not_a_fetch_read(line: str) -> None:
    assert not _reads_a_fetch(line)


def test_no_code_outside_envelope_decrypts_a_fetch() -> None:
    """Every reader asks ``envelope.load`` (#688): nothing else decrypts an
    archived fetch or reads its ciphertext. Writers (``payload_enc=``), the key
    rotation (a table and column name), the events table's own column and a
    marked manual-upload reader are not feed-fetch reads; the two tests above
    pin what the scan catches and allows."""
    offenders = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel in {"feed/envelope.py", "crypto.py"}:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if _reads_a_fetch(line):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert offenders == []


def test_the_mirror_identity_comes_from_the_provider(migrated_engine: Engine) -> None:
    """The sign-change guard's mirror identity is the provider's recipe with
    the raw amount negated (#638, #688); a row with no mirror (a provider
    that identifies rows by id) is left out of what a payload lists. The
    identities are keyed hashes, whose key lives in the database (#1097)."""
    account = {
        "id": "EX-1",
        "transactions": [{"posted": 1780000000, "amount": "-5.00", "description": "EXAMPLE"}],
    }
    mirrors = importer._mirror_hashes(account)
    assert mirrors == simplefin_provider.mirror_identities(account)
    assert mirrors == simplefin_provider.row_identities(account, mirror=True)
    negated = {"id": "EX-1", "transactions": [{**account["transactions"][0], "amount": "5.00"}]}
    assert mirrors == importer._row_hashes(negated)
    listing = importer._PayloadListing.of(
        account["transactions"] * 2, ["a", "b"], invert=False, mirrors=[None, "m"]
    )
    assert listing.mirrors == frozenset({"m"})
