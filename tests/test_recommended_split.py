# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Recommended split, match and transfer (#1486, decision 412): a split card
is not offered on a row while a match is proposed for it (the register, the
inbox and its counts), comes back when the proposal is rejected and is
withdrawn when it is confirmed; the reads carry what each preview shows.

Synthetic data only.
"""

import uuid
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient

from tests.test_hand_entry_settlement import CHECKING
from tests.test_schedule_lines import (
    LINES,
    SALARY,
    TAXES,
    _feed,
    _head,
    _occurrence,
    _paycheck,
    _session,
    seeded,  # noqa: F401 (fixture re-export)
)


def _sweep() -> None:
    from purser import splits

    with _session() as session:
        splits.sync_split_suggestions(session)
        session.commit()


def _row(client: TestClient, tx_id: str) -> dict[str, Any]:
    resp = client.get("/transactions", params={"account": CHECKING, "limit": 200})
    assert resp.status_code == 200, resp.text
    (row,) = [r for r in resp.json()["items"] if r["id"] == tx_id]
    return row


def _open_split_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "split"})
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()
    return items


def _split_count(client: TestClient) -> int:
    resp = client.get("/suggestions/counts")
    assert resp.status_code == 200, resp.text
    return int(resp.json()["split"])


def _last_time(client: TestClient) -> tuple[str, str]:
    """A person's split of an earlier paycheck, and a new bank row with a
    "split like last time?" card: (the earlier row, the new row)."""
    earlier = _feed()
    resp = client.put(
        f"/transactions/{earlier}/split",
        json={
            "lines": [
                {"category": SALARY, "amount": "3000.00"},
                {"category": TAXES, "amount": "-500.00"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    bank = _feed("2503.12")
    _sweep()
    assert len(_open_split_cards(client)) == 1
    return earlier, bank


def _propose(occurrence: str, bank: str) -> str:
    from purser.models import Match

    with _session() as session:
        match = Match(
            expected_id=uuid.UUID(occurrence),
            posted_id=uuid.UUID(bank),
            score=0.8,
            state="proposed",
        )
        session.add(match)
        session.commit()
        return str(match.id)


def test_the_card_previews_its_lines_and_what_it_copies(seeded: None, client: TestClient) -> None:
    _, bank = _last_time(client)
    row = _row(client, bank)
    card = row["split_card"]
    assert card["id"] == row["split_card_id"]
    lines = {line["target"]: Decimal(line["amount"]) for line in card["lines"]}
    # The difference goes to the largest category line; the lines add up.
    assert lines == {SALARY: Decimal("3003.12"), TAXES: Decimal("-500.00")}
    assert sum(lines.values()) == Decimal(row["amount"])
    assert Decimal(card["copied_from_amount"]) == Decimal("2500.00")
    assert card["copied_from_date"] is not None
    assert (card["payee"], card["schedule"]) == ("ACME", None)


def test_no_split_while_a_match_is_proposed_and_back_after_not_this_one(
    seeded: None, client: TestClient
) -> None:
    _, bank = _last_time(client)
    schedule = _paycheck(client, lines=None, amount="2500.00")
    match_id = _propose(_occurrence(client, schedule["id"]), bank)

    row = _row(client, bank)
    assert (row["split_card_id"], row["split_card"]) == (None, None)
    assert _open_split_cards(client) == []
    assert _split_count(client) == 0

    resp = client.post(f"/matching/{match_id}/reject")
    assert resp.status_code == 200, resp.text
    assert _row(client, bank)["split_card"] is not None
    assert len(_open_split_cards(client)) == 1


def test_a_proposal_on_a_corrected_row_holds_the_card_too(seeded: None, client: TestClient) -> None:
    """The card names the bank line's first row; a proposal on a correction's
    replacement (the row recategorized since) holds it all the same."""
    _, bank = _last_time(client)
    resp = client.patch(f"/transactions/{bank}", json={"category": SALARY})
    assert resp.status_code == 200, resp.text
    head = _head(bank)
    assert head != bank
    schedule = _paycheck(client, lines=None, amount="2500.00")
    _propose(_occurrence(client, schedule["id"]), head)
    assert _open_split_cards(client) == []
    assert _split_count(client) == 0
    assert _row(client, bank)["split_card"] is None


def test_confirming_the_match_withdraws_the_card(seeded: None, client: TestClient) -> None:
    _, bank = _last_time(client)
    schedule = _paycheck(client, lines=None, amount="2500.00")
    match_id = _propose(_occurrence(client, schedule["id"]), bank)
    resp = client.post(f"/matching/{match_id}/confirm")
    assert resp.status_code == 200, resp.text
    assert _open_split_cards(client) == []
    resp = client.get("/suggestions", params={"kind": "split", "status": "withdrawn"})
    (card,) = resp.json()
    assert card["status"] == "withdrawn"
    # The sweep does not offer it again.
    _sweep()
    assert _open_split_cards(client) == []


def test_a_row_matched_before_the_sweep_gets_no_card(seeded: None, client: TestClient) -> None:
    earlier = _feed()
    resp = client.put(
        f"/transactions/{earlier}/split",
        json={
            "lines": [
                {"category": SALARY, "amount": "3000.00"},
                {"category": TAXES, "amount": "-500.00"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    bank = _feed("2503.12")
    schedule = _paycheck(client, lines=None, amount="2500.00")
    resp = client.post(
        "/matching/match",
        json={"expected_id": _occurrence(client, schedule["id"]), "posted_id": bank},
    )
    assert resp.status_code == 200, resp.text
    _sweep()
    assert _open_split_cards(client) == []


def test_a_proposal_names_what_confirming_gives_the_row(seeded: None, client: TestClient) -> None:
    bank = _feed("2503.12")
    with_lines = _paycheck(client, payee="Acme Payroll")
    _propose(_occurrence(client, with_lines["id"]), bank)
    flat = _paycheck(client, lines=None, amount="80.00", category=TAXES, payee="Example Tax")
    other = _feed("80.00")
    _propose(_occurrence(client, flat["id"]), other)

    resp = client.get("/matching/proposed")
    assert resp.status_code == 200, resp.text
    by_posted = {m["posted_id"]: m for m in resp.json()}
    split = by_posted[bank]
    assert split["schedule_name"] == "Acme Payroll"
    # What released clients read keeps its meaning (decisions 312, 426): the
    # schedule's own lines, or the occurrence's category.
    assert (split["expected_category"], split["expected_amount"]) == (None, "2500.0000")
    assert [(line["target"], Decimal(line["amount"])) for line in split["expected_lines"]] == [
        (line["category"], Decimal(line["amount"])) for line in LINES
    ]
    assert split["recorded_category"] is None
    assert [(line["target"], Decimal(line["amount"])) for line in split["recorded_lines"]] == [
        (SALARY, Decimal("4003.12")),
        *((line["category"], Decimal(line["amount"])) for line in LINES[1:]),
    ]
    one = by_posted[other]
    assert (one["expected_category"], one["expected_lines"]) == (TAXES, [])
    assert (one["schedule_name"], one["recorded_category"], one["recorded_lines"]) == (
        "Example Tax",
        TAXES,
        [],
    )


def test_an_entered_occurrence_names_its_own_lines_not_its_schedule_s(
    seeded: None, client: TestClient
) -> None:
    """Decision 308: an entered occurrence is a split with its own lines, and
    a match splits the bank row with those; the schedule's template may say
    otherwise since. The preview reads the entry's (``splits.describe_lines``)."""
    from tests.test_scheduled_split_lines import _entered

    schedule, occurrence = _entered(client)
    resp = client.patch(
        f"/schedules/{schedule['id']}",
        json={
            "lines": [
                {"category": SALARY, "amount": "4100.00"},
                {"category": TAXES, "amount": "-1600.00"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    bank = _feed("2500.00")
    _propose(occurrence, bank)
    (proposal,) = [m for m in client.get("/matching/proposed").json() if m["posted_id"] == bank]
    for field in ("expected_lines", "recorded_lines"):
        lines = sorted((line["target"], Decimal(line["amount"])) for line in proposal[field])
        assert lines == sorted((line["category"], Decimal(line["amount"])) for line in LINES)
    # Null where the entry has a leg on a second account, as before.
    assert proposal["expected_amount"] is None
    assert Decimal(proposal["expected_row_amount"]) == Decimal("2500.00")


def test_the_match_s_own_card_stays_when_it_is_confirmed(seeded: None, client: TestClient) -> None:
    """A manual entry's split that asks (decision 189) writes the row's card
    with the entry as its template; confirming that match keeps it, while a
    like-last-time card goes (#1486 review)."""
    from purser import splits, suggestions
    from purser.models import Suggestion

    _, bank = _last_time(client)
    (card,) = _open_split_cards(client)
    entry = uuid.uuid4()
    with _session() as session:
        row = session.get(Suggestion, uuid.UUID(card["id"]))
        assert row is not None
        draft = dict(row.draft)
        row.draft = {**draft, "template_id": str(entry)}
        session.flush()
        assert not splits.withdraw_for_match(
            session, uuid.UUID(bank), match_id=uuid.uuid4(), expected_id=entry, actor_token_id=None
        )
        row.draft = draft
        session.flush()
        assert splits.withdraw_for_match(
            session,
            uuid.UUID(bank),
            match_id=uuid.uuid4(),
            expected_id=uuid.uuid4(),
            actor_token_id=None,
        )
        assert row.status == suggestions.STATUS_WITHDRAWN
        session.commit()


def test_undoing_the_match_brings_the_card_back(seeded: None, client: TestClient) -> None:
    _, bank = _last_time(client)
    schedule = _paycheck(client, lines=None, amount="2500.00")
    match_id = _propose(_occurrence(client, schedule["id"]), bank)
    assert client.post(f"/matching/{match_id}/confirm").status_code == 200
    assert _open_split_cards(client) == []
    resp = client.post(f"/matching/{match_id}/unmatch")
    assert resp.status_code == 200, resp.text
    (card,) = _open_split_cards(client)
    assert _row(client, bank)["split_card"]["id"] == card["id"]


def test_the_sweep_withdraws_a_card_on_a_row_a_match_settled(
    seeded: None, client: TestClient
) -> None:
    """A card open on a row a confirmed match settled (one the sweep raced,
    or open before decision 412) goes at the next sweep."""
    from purser.models import Match

    _, bank = _last_time(client)
    schedule = _paycheck(client, lines=None, amount="2500.00")
    with _session() as session:
        session.add(
            Match(
                expected_id=uuid.UUID(_occurrence(client, schedule["id"])),
                posted_id=uuid.UUID(bank),
                score=1.0,
                state="confirmed",
            )
        )
        session.commit()
    assert len(_open_split_cards(client)) == 1
    _sweep()
    assert _open_split_cards(client) == []
