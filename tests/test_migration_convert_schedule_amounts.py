"""Migration 0168 (#1927, decision 513): every schedule, the open proposals and
the payments planned for a fixed amount follow the choice the form offers.
Synthetic data only.

``fixtures/schedule_change_drafts.json`` holds proposals as the code before
0168 filed them, one per saved combination and edit, without the keys an edit
leaves empty."""

import importlib.util
import itertools
import json
import uuid
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import text

from purser import amount_choice as choices
from purser import schedules as service
from purser.models import Schedule, Suggestion, Transaction
from tests.test_amount_choice import offered
from tests.test_schedule_figures import CLOSE_DAY, Setting, World, settings, world

__all__ = ["world"]

ROOT = Path(__file__).parent
DRAFTS = ROOT / "fixtures" / "schedule_change_drafts.json"
D = Decimal


@pytest.fixture(scope="module")
def migration() -> ModuleType:
    path = ROOT.parent / "migrations" / "versions" / "0168_convert_schedule_amounts.py"
    spec = importlib.util.spec_from_file_location("migration_0168", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(world: World, migration: ModuleType) -> None:
    """The migration over what the test saved."""
    world.session.flush()
    with Operations.context(MigrationContext.configure(world.session.connection())):
        migration.upgrade()
    world.session.expire_all()


def as_before(world: World, setting: Setting) -> Schedule:
    """A schedule that still stores its old settings."""
    schedule = world.schedule(setting)
    setting.old.put(schedule)
    world.session.flush()
    return schedule


def test_every_combination_becomes_the_choice_a_request_by_old_names_saves(
    world: World, migration: ModuleType
) -> None:
    for close_day in (CLOSE_DAY, None):
        with world.session.begin_nested() as undo:
            made = [
                (setting, as_before(world, setting).id)
                for setting in settings()
                if setting.close_day == close_day and not setting.payments
            ]
            world.card.statement_close_day = world.unused.statement_close_day = close_day
            run(world, migration)
            for setting, schedule_id in made:
                schedule = world.session.get_one(Schedule, schedule_id)
                assert choices.Settings.of(schedule) == setting.stored, setting.key
            undo.rollback()
        world.session.expire_all()


def test_what_is_converted_is_offered_and_stays(migration: ModuleType) -> None:
    """Reading it needs no closing day, and converting it again changes nothing."""
    other = {
        "bill": None,
        "transfer": "savings",
        "loan_payment": "loan",
        "card_payment": "credit_card",
    }
    stored = [(s.stored, s.kind) for s in settings()]
    stored += [(choices.edited(None, request, kind=kind), kind) for kind, request in offered()]
    for (have, kind), close_day in itertools.product(stored, (CLOSE_DAY, None)):
        choice = choices.shown(have, kind)
        assert choices.is_offered(choice, kind) or (kind, choice.amount_from) == (
            "card_payment",
            "estimate",
        )
        assert choices.stored(choice, have.amount, kind) == have
        assert choices.from_old_names(have, kind, close_day) == have
        again, named = migration.convert(vars(have), other[kind], close_day)
        assert again == vars(have)
        assert named == (choice.amount_from, choice.estimate_from, choice.estimate_count)


def test_planned_payments_of_a_fixed_amount_follow_at_once(
    world: World, migration: ModuleType
) -> None:
    setting = Setting(
        "card", "estimated", "rolling_avg_3", "-40.00", "fixed", "fixed", close_day=CLOSE_DAY
    )
    schedule = world.schedule(setting)
    schedule.rrule = "FREQ=WEEKLY;BYDAY=MO"
    service.materialize_schedule(world.session, schedule)
    setting.old.put(schedule)

    def planned() -> list[Transaction]:
        return service._live_instances(world.session, schedule)

    def legs() -> list[set[tuple[uuid.UUID, Decimal]]]:
        return [{(leg.account_id, D(leg.amount)) for leg in tx.postings} for tx in planned()]

    checking, card = world.checking.id, world.card.id
    for tx in planned():
        service._set_instance_amount(world.session, tx, D("-102.00"), checking)
    pinned, confirmed = planned()[1:3]
    pinned.schedule_pinned_at = sa.func.now()
    world.session.flush()
    world.session.execute(
        text(
            "UPDATE instance_certainty SET amount_state = 'confirmed', amount_value = -102,"
            " amount_source = 'user', amount_as_of = '2026-03-10', amount_note_enc = NULL,"
            " amount_set_at = now(), amount_set_by = (SELECT id FROM api_tokens LIMIT 1)"
            " WHERE transaction_id = :id"
        ),
        {"id": confirmed.id},
    )
    run(world, migration)
    assert legs()[:4] == [{(checking, D(-size)), (card, D(size))} for size in (40, 102, 102, 40)]


def test_a_payment_that_lost_its_figure_goes_at_the_nightly_run(
    world: World, migration: ModuleType
) -> None:
    """The balance of a card with no closing day, no past payment and no amount
    sizes the next payment only."""
    schedule = as_before(world, Setting("card", "estimated", "counterparty_balance", None))
    service.materialize_schedule(world.session, schedule)
    world.session.flush()

    def planned() -> list[str]:
        rows = service._live_instances(world.session, schedule)
        return [f"{tx.date} {service.occurrences.amount_of(tx, schedule)}" for tx in rows]

    assert planned() == ["2026-03-28 -401.0000", "2026-04-28 -401.0000"]
    run(world, migration)
    service.materialize_all(world.session)
    assert planned() == ["2026-03-28 -401.0000"]


def _draft(world: World, row: dict[str, Any], schedule: Schedule) -> dict[str, Any]:
    draft = json.loads(json.dumps(row["draft"])) | {"schedule_id": str(schedule.id)}
    ids = {
        "liabilities.card": world.card.id,
        "liabilities.loan": world.loan.id,
        "assets.savings": world.savings.id,
    }
    for side in ("current", "proposed"):
        if path := draft[side].get("counterparty_account_id"):
            draft[side]["counterparty_account_id"] = str(ids[path])
    return dict(draft)


def _suggest(world: World, kind: str, draft: dict[str, Any], schedule: Schedule | None) -> Any:
    row = Suggestion(
        kind=kind,
        fingerprint=f"{kind}:{uuid.uuid4()}",
        source="agent",
        draft=draft,
        subject_schedule_id=schedule.id if schedule is not None else None,
        subject_account_id=world.checking.id,
    )
    world.session.add(row)
    world.session.flush()
    return row.id


@pytest.mark.timeout(600)  # some 180 proposals, each accepted over REST
def test_an_open_change_still_applies(
    world: World, client: TestClient, migration: ModuleType
) -> None:
    """Each proposal filed before is accepted, and gives the schedule the
    choice its old settings meant."""
    by_key = {setting.key: setting for setting in settings()}
    drafts = json.loads(DRAFTS.read_text())
    assert len(drafts) > 150
    withdrawn = 0
    refused = []
    for row in drafts:
        setting = by_key[row["setting"]]
        world.session.execute(text("UPDATE schedules SET status = 'ended'"))
        schedule = as_before(world, setting)
        draft = _draft(world, row, schedule)
        old = vars(setting.old) | {
            key: D(value) if key == "amount" and value is not None else value
            for key, value in draft["proposed"].items()
            if key in migration.SETTINGS
        }
        kind = setting.kind
        if "counterparty_account_id" in draft["proposed"]:
            kind = "transfer"
        wanted = choices.from_old_names(choices.Settings(**old), kind, setting.close_day)
        card = _suggest(world, "schedule_update", draft, schedule)
        run(world, migration)
        world.session.commit()
        listed = {c["id"]: c for c in client.get("/suggestions").json()}
        if str(card) not in listed:
            # What it asked for is what the schedule now has.
            assert wanted == setting.stored and not {"memo"} & set(draft["proposed"])
            withdrawn += 1
            continue
        resp = client.post(f"/suggestions/{card}/decide", json={"decision": "accept"})
        if resp.status_code != 200:
            refused.append((row["draft"]["proposed"], resp.text))
            continue
        world.session.expire_all()
        now = world.session.get_one(Schedule, schedule.id)
        assert choices.Settings.of(now) == wanted, row
        assert now.memo == draft["proposed"].get("memo")
        assert now.amount_match == draft["proposed"].get("amount_match", "exact"), row
    # An average of four past payments on a card, which no request can name for
    # a payment that is now a minimum due: withdrawn, with the reason.
    [(proposed, answer)] = refused
    assert (proposed["estimate_window"], proposed["payment_amount"]) == (4, None)
    assert "schedule_change_withdrawn" in answer
    assert 0 < withdrawn < 20


CARD = "liabilities.card"


@pytest.mark.parametrize(
    ("to", "close_day", "old", "becomes"),
    [
        (None, None, ("fixed", "-20.00", None), ("fixed", None, None)),
        (None, None, ("estimated", "-20.00", "rolling_avg_3"), ("estimate", "average", 3)),
        (CARD, CLOSE_DAY, ("estimated", None, "last"), ("statement_balance", "average", 6)),
        (
            CARD,
            None,
            ("estimated", None, "counterparty_balance"),
            ("current_balance", "average", 6),
        ),
        # Estimated from its own past payments: not among a new one's choices.
        (CARD, None, ("estimated", "-20.00", "rolling_avg_3"), None),
        (
            "liabilities.loan",
            None,
            ("estimated", None, "counterparty_balance"),
            ("current_balance", None, None),
        ),
        (
            "assets.savings",
            None,
            ("estimated", "-20.00", "counterparty_balance"),
            ("estimate", "average", 3),
        ),
    ],
)
def test_an_open_proposal_for_a_new_schedule_names_its_choice(
    world: World,
    client: TestClient,
    migration: ModuleType,
    to: str | None,
    close_day: int | None,
    old: tuple[str, str | None, str | None],
    becomes: tuple[str, str | None, int | None] | None,
) -> None:
    world.card.statement_close_day = close_day
    amount_type, amount, basis = old
    draft = {
        "version": 1,
        "name": "Example",
        "account": "assets.checking",
        "counterparty_account": to,
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=28",
        "dtstart": "2026-03-28",
        "amount_type": amount_type,
        "amount": amount,
        "estimate_basis": basis,
        "payee": None if to else "Example Water",
    }
    card = _suggest(world, "schedule", draft, None)
    run(world, migration)
    world.session.commit()
    [listed] = client.get("/suggestions").json()
    names = ("amount_from", "estimate_from", "estimate_count")
    shown = tuple(listed["draft"].get(name) for name in names)
    assert shown == (becomes or (None, None, None))
    # The 2027.1.0 apps read these.
    assert listed["draft"]["amount_type"] == amount_type
    assert (
        client.post(f"/suggestions/{card}/decide", json={"decision": "accept"}).status_code == 200
    )
    [schedule] = client.get("/schedules").json()
    assert tuple(schedule[name] for name in names) == (becomes or ("estimate", "average", 3))
