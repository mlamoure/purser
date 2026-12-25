"""The transfer candidate list pairs only the amounts its answer can have,
and gives exactly the whole history's pairs (#1431).

``transfers.candidate_pairs(session)`` with no ``amounts`` is the pairing as
it was before #1431: every row of the pool, every waiting side. Each read of
``matching.list_transfer_candidates`` — the whole list, one account's, a
lookback — must name the same pairs, in the same order, as that pairing
filtered the same way."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import clock, matching, transfers
from purser.db import get_sessionmaker
from purser.models import Account
from tests.conftest import ADMIN_SETUP, reset_db
from tests.test_entry_counts_until_cleared import _transfer_receipt
from tests.test_hand_entry_settlement import _connect
from tests.test_matching import _imported
from tests.test_pending_transfer_match import _occurrence
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _ago,
    _pair,
    seeded,  # noqa: F401
)

LOOKBACKS = (None, 0, 7, 60)


def assert_narrowed_reads_are_the_whole_history(session: Session) -> int:
    """Every read the route can make, against the un-narrowed pairing.
    Returns how many pairs the whole history has."""
    whole = transfers.candidate_pairs(session)
    accounts = session.scalars(select(Account.id).where(Account.is_virtual.is_(False))).all()
    for lookback in LOOKBACKS:
        cutoff = clock.ledger_today() - timedelta(days=lookback) if lookback is not None else None
        for account in (None, *accounts):
            want = [
                (pair.outgoing_id, pair.incoming_id, pair.amount, pair.date_gap_days)
                for pair, outgoing, incoming in whole
                if (cutoff is None or max(outgoing.date, incoming.date) >= cutoff)
                and (
                    account is None
                    or any(
                        p.account_id == account
                        for p in matching._real_legs(outgoing) + matching._real_legs(incoming)
                    )
                )
            ]
            got = [
                (c["outgoing_id"], c["incoming_id"], c["amount"], c["date_gap_days"])
                for c in matching.list_transfer_candidates(
                    session, lookback_days=lookback, account_id=account
                )
            ]
            assert got == want, (lookback, account)
    return len(whole)


# A few amounts, so rows compete for one counterpart, and days that span the
# household window (5), the band (to 7), a rule's wider window (to 14) and the
# lookbacks above. The fourth account keeps another currency: the same
# numbers there are other money and never pair with the dollar accounts'.
AMOUNTS = st.sampled_from(["20.00", "35.00", "50.00"])
# Mostly inside two weeks, where rows compete; some far back, for the lookbacks.
DAYS_AGO = st.integers(0, 10) | st.integers(0, 10) | st.integers(0, 10) | st.integers(0, 70)
EURO = "assets.euro_savings"
ACCOUNTS = (CHECKING, SAVINGS, CARD, EURO)
ROWS = st.lists(
    st.tuples(
        st.integers(0, 3),  # account
        AMOUNTS,
        st.booleans(),  # outgoing
        DAYS_AGO,
        st.sampled_from(["posted", "posted", "pending"]),
        # A bank row from a fetch (a first receipt must be one), an import
        # with no fetch, or a row entered by hand.
        st.sampled_from(["fed", "fed", "import", "human"]),
    ),
    min_size=2,
    max_size=14,
)
# (from, to = from + step on the three dollar accounts, amount, days ago)
HAND_TRANSFERS = st.lists(
    st.tuples(st.integers(0, 2), st.integers(1, 2), AMOUNTS, DAYS_AGO),
    max_size=3,
)
# Entered occurrences of an estimated scheduled transfer: each side takes its
# first bank receipt by score inside match_days, at another amount than the
# estimate (decision 377's one exception to pairing by exact amount).
# Each comes with bank receipts near it, described as the schedule is: on its
# outgoing or incoming account, at one of AMOUNTS, a few days either side.
RECEIPTS = st.lists(st.tuples(st.booleans(), AMOUNTS, st.integers(-3, 3)), min_size=1, max_size=3)
ESTIMATED = st.lists(
    st.tuples(
        st.integers(0, 2),
        st.integers(1, 2),
        st.sampled_from(["36.00", "48.00", "21.50"]),
        st.integers(3, 12),  # days ago
        st.integers(1, 5),  # match_days
        st.sampled_from(["any", "within"]),
        RECEIPTS,
    ),
    max_size=2,
)
# A transfer_link rule declaring an account pair, with its own wider window:
# the candidate list's rule stage.
# It comes with one pair of bank rows on its accounts, farther apart than the
# household window and up to its own (booked after it is active, so they stay
# candidates).
RULE = st.none() | st.tuples(
    st.integers(0, 2), st.integers(1, 2), st.integers(8, 14), AMOUNTS, st.integers(6, 14)
)
# A scheduled transfer's occurrence and the bank row the matcher holds for it
# (decision 65): the held row pairs only with the occurrence's other side.
HOLD = st.none() | st.tuples(
    st.integers(0, 2),
    st.integers(1, 2),
    AMOUNTS,
    st.integers(0, 6),
    st.booleans(),  # the other side's bank row arrives after the matcher ran
)


def _fed_row(
    account: str, amount: str, on: date, status: str, description: str = "EXAMPLE BANK ROW"
) -> None:
    """A bank row from a fetch of the account's feed, as the importer books it."""
    from purser import crypto, ledger
    from purser.core.ledger import Origin, Status
    from purser.feed.importer import _uncategorized
    from purser.models import RawFetch

    with get_sessionmaker()() as session:
        mapped = session.scalars(select(Account).where(Account.path == account)).one()
        assert mapped.connection_id is not None
        fetch = RawFetch(
            connection_id=mapped.connection_id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt("{}"),
        )
        session.add(fetch)
        session.flush()
        ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=str(_uncategorized(session, income=Decimal(amount) > 0).id),
            amount=Decimal(amount),
            date=on,
            description=description,
            requested_status=Status(status),
            origin=Origin.IMPORT,
            source_fetch_id=fetch.id,
            content_hash=uuid.uuid4().hex,
            token=None,
        )
        session.commit()


def _occurrence_of(client: TestClient, body: dict[str, object]) -> str:
    response = client.post("/schedules", json={"once": True, **body})
    assert response.status_code == 201, response.text
    detail = client.get(f"/schedules/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    return str(detail.json()["instances"][0]["transaction_id"])


# Its own time limit (#1444): about 1.5 minutes on a loaded developer box,
# and CI runs about three times slower.
@pytest.mark.timeout(600)
@settings(
    max_examples=30,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    rows=ROWS,
    hand_transfers=HAND_TRANSFERS,
    estimated=ESTIMATED,
    rule=RULE,
    hold=HOLD,
    reject=st.booleans(),
)
def test_every_narrowed_read_is_the_whole_history_s_pairs(
    migrated_engine: Engine,
    client: TestClient,
    rows: list[tuple[int, str, bool, int, str, str]],
    hand_transfers: list[tuple[int, int, str, int]],
    estimated: list[tuple[int, int, str, int, int, str, list[tuple[bool, str, int]]]],
    rule: tuple[int, int, int, str, int] | None,
    hold: tuple[int, int, str, int, bool] | None,
    reject: bool,
) -> None:
    """Bank rows (fed or not) and hand rows of a few amounts on four
    accounts, one in another currency, posted and pending; transfers entered
    by hand (their unbacked sides wait for a bank row); entered estimated
    occurrences, which take a first receipt of another amount; a
    transfer_link rule with its own wider window; a bank row held for a
    scheduled transfer; and a pair rejected as not a transfer."""
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
    ids: dict[str, str] = {}
    for name, type_, path, currency in (
        ("Everyday", "checking", CHECKING, "USD"),
        ("Reserve", "savings", SAVINGS, "USD"),
        ("Rewards", "credit_card", CARD, "USD"),
        ("Euro reserve", "savings", EURO, "EUR"),
    ):
        response = client.post(
            "/accounts", json={"name": name, "type": type_, "path": path, "currency": currency}
        )
        assert response.status_code == 201, response.text
        ids[path] = response.json()["id"]
    response = client.post(
        "/categories",
        json={"name": "Utilities", "type": "category_expense", "path": "expenses.utilities"},
    )
    assert response.status_code == 201, response.text
    _connect(*ACCOUNTS)
    for account, amount, outgoing, days_ago, status, origin in rows:
        signed = f"-{amount}" if outgoing else amount
        path = ACCOUNTS[account]
        if path == EURO:  # the other currency's bank rows, both legs in euros
            origin = "import"
        if origin == "fed":
            _fed_row(path, signed, _ago(days_ago), status)
        elif origin == "import":
            _imported(
                client,
                migrated_engine,
                path,
                signed,
                _ago(days_ago),
                payee="EXAMPLE BANK ROW",
                status=status,
                currency="EUR" if path == EURO else "USD",
                content_hash=f"hash-{uuid.uuid4()}",
            )
        else:
            response = client.post(
                "/transactions",
                json={
                    "account": path,
                    "category": "expenses.utilities",
                    "amount": signed,
                    "date": _ago(days_ago).isoformat(),
                    "status": status,
                },
            )
            assert response.status_code == 201, response.text
    for source, step, amount, days_ago in hand_transfers:
        response = client.post(
            "/transactions/transfer",
            json={
                "from_account": ACCOUNTS[source],
                "to_account": ACCOUNTS[(source + step) % 3],
                "amount": amount,
                "date": _ago(days_ago).isoformat(),
                "status": "pending",
            },
        )
        assert response.status_code == 201, response.text
    for source, step, amount, days_ago, match_days, amount_match, receipts in estimated:
        name = f"Example estimated transfer {uuid.uuid4().hex[:6]}"
        entry = _occurrence_of(
            client,
            {
                "payee": name,
                "account": ACCOUNTS[source],
                "counterparty_account": ACCOUNTS[(source + step) % 3],
                "amount": f"-{amount}",
                "amount_type": "estimated",
                "amount_match": amount_match,
                **({"within_percent": "50"} if amount_match == "within" else {}),
                "match_days": match_days,
                "dtstart": _ago(days_ago).isoformat(),
                "autopost_policy": "wait_for_match",
            },
        )
        response = client.post(f"/expected/{entry}/enter")
        assert response.status_code == 200, response.text
        for outgoing, receipt, offset in receipts:
            _fed_row(
                ACCOUNTS[source] if outgoing else ACCOUNTS[(source + step) % 3],
                f"-{receipt}" if outgoing else receipt,
                _ago(days_ago + offset),
                "posted",
                description=name,
            )
    if rule is not None:
        source, step, window_days, amount, gap = rule
        response = client.post(
            "/rules",
            json={
                "type": "transfer_link",
                "pair_account_a": ids[ACCOUNTS[source]],
                "pair_account_b": ids[ACCOUNTS[(source + step) % 3]],
                "window_days": window_days,
            },
        )
        assert response.status_code == 201, response.text
        rule_id = response.json()["id"]
        refused = client.post(f"/rules/{rule_id}/state", json={"state": "active"})
        if refused.status_code == 422:  # it would link pairs now: confirm the count
            count = int(refused.json()["detail"].split("would link ")[1].split(" ")[0])
            refused = client.post(
                f"/rules/{rule_id}/state", json={"state": "active", "confirm_links": count}
            )
        assert refused.status_code == 200, refused.text
        _fed_row(ACCOUNTS[source], f"-{amount}", _ago(gap), "posted")
        _fed_row(ACCOUNTS[(source + step) % 3], amount, _ago(0), "posted")
    if hold is not None:
        source, step, amount, days_ago, other_side = hold
        name = "Example scheduled transfer"
        _occurrence_of(
            client,
            {
                "payee": name,
                "account": ACCOUNTS[source],
                "counterparty_account": ACCOUNTS[(source + step) % 3],
                "amount": f"-{amount}",
                "dtstart": _ago(days_ago).isoformat(),
                "autopost_policy": "wait_for_match",
            },
        )
        _fed_row(ACCOUNTS[source], f"-{amount}", _ago(days_ago), "posted", description=name)
        with get_sessionmaker().begin() as session:
            matching.run_matching(session)
        if other_side:
            _fed_row(ACCOUNTS[(source + step) % 3], amount, _ago(max(days_ago - 1, 0)), "posted")
    if reject:
        with get_sessionmaker()() as session:
            found = transfers.candidate_pairs(session)
        if found:
            pair = found[0][0]
            client.post(
                "/matching/transfer-candidates/reject",
                json={"outgoing_id": str(pair.outgoing_id), "incoming_id": str(pair.incoming_id)},
            )  # a join to a waiting side is refused (422): the ledger stays as it is
    with get_sessionmaker()() as session:
        assert_narrowed_reads_are_the_whole_history(session)


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("competitor", [True, False])
def test_an_estimated_entry_takes_a_row_of_another_amount_in_every_read(
    admin_client: TestClient, migrated_engine: Engine, competitor: bool
) -> None:
    """An entered transfer of an estimated amount takes its first bank
    receipt by its schedule's criteria (``_takes_first_receipt``): its -120.00
    side takes the bank's -117.35. A narrowed read must still offer that
    join, and the row it takes must still leave the band, where a +117.35
    row on the card six days earlier would otherwise take it."""
    _connect(CHECKING, SAVINGS)
    entry = _occurrence(admin_client, enter=True)
    receipt = _transfer_receipt(CHECKING, "-117.35", description="Transfer to Reserve")
    if competitor:
        _imported(admin_client, migrated_engine, CARD, "117.35", _ago(6), payee="EXAMPLE CREDIT")
    with get_sessionmaker()() as session:
        whole = {
            frozenset((str(pair.outgoing_id), str(pair.incoming_id)))
            for pair, _, _ in transfers.candidate_pairs(session)
        }
        assert whole == {frozenset((receipt, entry))}
        assert assert_narrowed_reads_are_the_whole_history(session) == 1
        # The register's answer to the save is the same pair (decision 242),
        # narrowed to the receipt's own amount.
        saved = transfers.save_candidates(session, matching._load_tx(session, uuid.UUID(receipt)))
        assert [str(c.other.id) for c in saved] == [entry]


@pytest.mark.usefixtures("seeded")
def test_one_row_s_joins_to_two_waiting_sides_come_nearest_first(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    """A row that fits two transfers' waiting sides offers both, nearest
    first, whatever order a query returns the transfers in: the whole read
    and a narrowed one plan that query differently (#1431). The farther
    transfer is entered first, so the table's own order is the wrong one."""
    row = _imported(
        admin_client, migrated_engine, CARD, "-35.00", _ago(1), content_hash=f"hash-{uuid.uuid4()}"
    )
    entered = {}
    for days_ago in (3, 1):
        response = admin_client.post(
            "/transactions/transfer",
            json={
                "from_account": CARD,
                "to_account": CHECKING,
                "amount": "35.00",
                "date": _ago(days_ago).isoformat(),
                "status": "pending",
            },
        )
        assert response.status_code == 201, response.text
        entered[days_ago] = response.json()["id"]
    with get_sessionmaker()() as session:
        pairs = [
            (str(pair.outgoing_id), str(pair.incoming_id), pair.date_gap_days)
            for pair, _, _ in transfers.candidate_pairs(session)
        ]
        assert pairs == [(row, entered[1], 0), (row, entered[3], 2)]
        assert assert_narrowed_reads_are_the_whole_history(session) == 2


@pytest.mark.usefixtures("seeded")
def test_the_route_reads_one_account_s_pairs(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    to_card = _pair(admin_client, migrated_engine, "40.00", 2, 1, to=CARD)
    to_savings = _pair(admin_client, migrated_engine, "60.00", 30, 30, to=SAVINGS)

    def pairs(**params: object) -> list[tuple[str, str]]:
        response = admin_client.get("/matching/transfer-candidates", params=params)
        assert response.status_code == 200, response.text
        return [(c["outgoing_id"], c["incoming_id"]) for c in response.json()]

    assert pairs() == [to_savings, to_card]
    assert pairs(account=CHECKING) == [to_savings, to_card]
    assert pairs(account=CARD) == [to_card]
    assert pairs(account=SAVINGS) == [to_savings]
    accounts = {a["path"]: a["id"] for a in admin_client.get("/accounts").json()}
    assert pairs(account=accounts[CARD]) == [to_card]
    assert pairs(account=SAVINGS, lookback_days=7) == []
    assert pairs(account=CARD, lookback_days=7) == [to_card]
    assert pairs(account="expenses.utilities") == []
    missing = admin_client.get(
        "/matching/transfer-candidates", params={"account": "assets.nowhere"}
    )
    assert missing.status_code == 404, missing.text


def test_no_amount_pairs_nothing(clean_db: None, db_session: Session) -> None:
    assert transfers.candidate_pairs(db_session, amounts=set()) == []
    assert transfers.candidate_amounts(db_session) == set()


def test_an_amount_with_one_sign_is_left_out(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    for name, type_, path in (("Everyday", "checking", CHECKING), ("Rewards", "credit_card", CARD)):
        assert (
            admin_client.post(
                "/accounts", json={"name": name, "type": type_, "path": path}
            ).status_code
            == 201
        )
    _imported(admin_client, migrated_engine, CHECKING, "-12.34", _ago(1))
    _imported(admin_client, migrated_engine, CARD, "-12.34", _ago(1))
    _imported(admin_client, migrated_engine, CHECKING, "-25.00", _ago(1))
    _imported(admin_client, migrated_engine, CARD, "25.00", _ago(9))
    with get_sessionmaker()() as session:
        card = session.scalars(select(Account.id).where(Account.path == CARD)).one()
        assert transfers.candidate_amounts(session) == {Decimal("25.00")}
        assert transfers.candidate_amounts(session, account_id=card) == {Decimal("25.00")}
        assert transfers.candidate_amounts(session, since=_ago(5)) == {Decimal("25.00")}
        assert transfers.candidate_amounts(session, account_id=card, since=_ago(0)) == set()
