"""Every schedule's amount is stored as one of the choices the form offers
(#1927, decision 513).

Amount and Estimate from are fewer than the settings they replaced, so some
saved schedules held combinations the two fields cannot say. This rewrites
each of them to the choice it reads as, and with it the open proposals and the
payments already planned for a fixed amount. Other planned payments follow at
the nightly run (``schedules.materialize_daily``). The figures that move are
in tests/fixtures/schedule_figures_converted.json.

**This cannot be undone.** The settings a schedule had before are not kept, so
the downgrade leaves the converted ones, which the release before also reads.
Restore a backup from before the upgrade to get the old ones back.

Revision ID: 0168
Revises: 0167
"""

import json
import uuid
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from alembic import op

from purser import crypto

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None

Settings = dict[str, Any]
Choice = tuple[str, str | None, int | None]

SETTINGS = (
    "amount_type",
    "amount",
    "estimate_basis",
    "estimate_window",
    "payment_amount",
    "later_estimate",
    "later_window",
)
CHOICE = ("amount_from", "estimate_from", "estimate_count")
# What the older names of an edit are replaced by: its ``choice``.
OLD_EDIT = (*SETTINGS, "cycle_set")

BASIS = {
    "last": ("last", None),
    "rolling_avg_3": ("average", 3),
    "rolling_avg_12": ("average", 12),
    "same_time_last_year": ("last_year", None),
    "typed": ("typed", None),
    "none": ("none", None),
    "counterparty_balance": (None, None),
}
LATER = {
    "statement_average": "average",
    "same_cycle_last_year": "last_year",
    "last_statement": "last",
    "fixed": "typed",
    "none": "none",
}


def _kind(other: str | None) -> str:
    return {"credit_card": "card", "loan": "loan"}.get(other or "", "other")


def _choice(s: Settings, kind: str, close_day: int | None) -> Choice:
    """What the settings mean: what sizes the payments decides, so a card
    payment without a closing day is the estimate it runs on."""
    payment = s["payment_amount"] if kind == "card" else None
    if payment in ("fixed", "minimum_due") and s["amount"] is not None:
        return payment, None, None
    amount_from = "statement_balance" if payment == "cycle_to_date" else payment or "estimate"
    estimate: str | None
    count: int | None
    if payment is not None and close_day is not None:
        estimate = LATER[s["later_estimate"] or "statement_average"]
        count = (s["later_window"] or 6) if estimate == "average" else None
    elif s["amount_type"] == "fixed":
        if payment is None:
            return "fixed", None, None
        estimate, count = "typed", None
    elif s["estimate_basis"] == "rolling_avg":
        estimate, count = "average", s["estimate_window"]
    else:
        estimate, count = BASIS[s["estimate_basis"] or "rolling_avg_3"]
        if estimate is None and kind == "loan":
            return "current_balance", None, None
        if estimate is None and kind == "card":
            amount_from = "current_balance"
    if estimate is None or (estimate == "none" and amount_from in ("estimate", "minimum_due")):
        estimate, count = "average", 6 if kind == "card" else 3
    return amount_from, estimate, count


def _stored(choice: Choice, amount: Decimal | None) -> Settings:
    amount_from, estimate, count = choice
    out: Settings = dict.fromkeys(SETTINGS)
    out["amount"] = amount
    if amount_from == "fixed" or (amount_from == "minimum_due" and estimate is None):
        out["amount_type"] = "fixed"
        if amount_from == "minimum_due":
            out |= {"payment_amount": "minimum_due", "later_estimate": "statement_average"}
        return out
    out["amount_type"] = "estimated"
    if estimate is None:
        return out | {"estimate_basis": "counterparty_balance"}
    if estimate == "average" and count not in (3, 12):
        out |= {"estimate_basis": "rolling_avg", "estimate_window": count}
    else:
        out["estimate_basis"] = next(b for b, e in BASIS.items() if e == (estimate, count))
    if amount_from != "estimate":
        only_owed = (amount_from, estimate) == ("statement_balance", "none")
        out |= {
            "payment_amount": "cycle_to_date" if only_owed else amount_from,
            "later_estimate": next(name for name, e in LATER.items() if e == estimate),
            "later_window": None if count == 6 else count,
        }
    return out


def convert(s: Settings, other: str | None, close_day: int | None) -> tuple[Settings, Choice]:
    choice = _choice(s, _kind(other), close_day)
    return _stored(choice, s["amount"]), choice


def _wire(s: Settings, choice: Choice) -> dict[str, Any]:
    """The settings and the choice as a proposal shows them."""
    amount = None if s["amount"] is None else format(s["amount"].quantize(Decimal("0.0001")), "f")
    return {**s, "amount": amount, **dict(zip(CHOICE, choice, strict=True))}


def _account(ref: str | None, column: str) -> tuple[str | None, int | None]:
    if ref is None:
        return None, None
    cast = "uuid" if column == "id" else "ltree"
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT type, statement_close_day FROM accounts"
                f" WHERE {column} = CAST(:ref AS {cast})"
            ),
            {"ref": ref},
        )
        .one_or_none()
    )
    return (row.type, row.statement_close_day) if row is not None else (None, None)


def _new_schedule(draft: dict[str, Any]) -> dict[str, Any]:
    """A proposed schedule under the choice accepting it would save. One with
    no place among the choices keeps the older names."""
    if draft.get("amount_from") is not None:
        return draft
    other, close_day = _account(draft.get("counterparty_account"), "path")
    settings: Settings = dict.fromkeys(SETTINGS)
    settings |= {
        "amount_type": draft.get("amount_type") or "fixed",
        "amount": None if draft.get("amount") is None else Decimal(draft["amount"]),
        "estimate_basis": draft.get("estimate_basis"),
    }
    if settings["amount_type"] == "estimated" and close_day is not None:
        # A new payment to a card with a closing day pays its statement.
        settings |= {"payment_amount": "statement_balance", "later_estimate": "statement_average"}
    stored, choice = convert(settings, other, close_day)
    if _kind(other) == "card" and choice[0] == "estimate":
        return draft
    return draft | {
        "amount_type": stored["amount_type"],
        "estimate_basis": stored["estimate_basis"],
        **dict(zip(CHOICE, choice, strict=True)),
    }


def _change(draft: dict[str, Any], schedule: Any) -> dict[str, Any] | None:
    """A proposed change from and to converted settings; the draft itself when
    it does not touch the amount or no longer fits the schedule."""
    current, proposed = draft["current"], draft["proposed"]
    if not proposed.keys() & {*SETTINGS, *CHOICE, "counterparty_account_id"}:
        return draft
    old = {key: getattr(schedule, key) for key in SETTINGS}
    shown = _wire(old, (None, None, None))  # type: ignore[arg-type]
    if any(current[key] != shown[key] for key in current.keys() & {*SETTINGS}):
        return draft
    new = old | {key: proposed[key] for key in proposed.keys() & {*SETTINGS}}
    if new["amount"] is not None:
        new["amount"] = Decimal(new["amount"])
    now = (schedule.type, schedule.statement_close_day)
    then = now
    if "counterparty_account_id" in proposed:
        then = _account(proposed["counterparty_account_id"], "id")
    before, after = convert(old, *now), convert(new, *then)
    left, right = _wire(*before), _wire(*after)
    moved = [key for key in left if left[key] != right[key]]
    rest = [key for key in proposed if key not in left]
    if not moved and not rest:
        return None
    edit = {key: value for key, value in draft["_edit"].items() if key not in OLD_EDIT}
    if _kind(then[0]) == "card" and after[1][0] == "estimate":
        # The only choice a request cannot ask for keeps the older names, all
        # of them: the schedule may pay by statement or balance now.
        edit |= {key: right[key] for key in SETTINGS if key != "estimate_window"}
        edit["cycle_set"] = True
    else:
        edit["choice"] = {**{key: right[key] for key in (*CHOICE, "amount")}, "amount_set": True}
    # Stated, so that the default of another kind of amount is not taken.
    for key in ("amount_match", "within_amount", "within_percent"):
        value = proposed.get(key, getattr(schedule, key))
        edit = edit | {key: None if value is None else str(value)}
    return draft | {
        "current": {key: current[key] for key in rest} | {key: left[key] for key in moved},
        "proposed": {key: proposed[key] for key in rest} | {key: right[key] for key in moved},
        "_edit": edit,
    }


SCHEDULES = f"""
SELECT s.id, s.amount_match, s.within_amount, s.within_percent,
       o.type, o.statement_close_day, {", ".join(f"s.{key}" for key in SETTINGS)}
FROM schedules s LEFT JOIN accounts o ON o.id = s.counterparty_account_id
"""
# As ``schedules._resync_instances`` resizes a planned payment: not one a person
# edited, nor one whose amount is confirmed.
RESIZE = """
UPDATE postings p
SET amount = CASE WHEN p.account_id = s.account_id THEN s.amount ELSE -s.amount END
FROM transactions t JOIN schedules s ON s.id = t.schedule_id
WHERE p.transaction_id = t.id AND s.id = :id AND s.amount <> 0
  AND t.status = 'expected' AND t.superseded_by IS NULL AND t.schedule_pinned_at IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM instance_certainty c JOIN postings own ON own.transaction_id = t.id
    WHERE c.transaction_id = t.id AND own.account_id = s.account_id
      AND c.amount_state = 'confirmed' AND c.amount_value = own.amount)
"""


def _proposals(schedules: dict[uuid.UUID, Any]) -> None:
    bind = op.get_bind()
    for row in bind.execute(
        sa.text(
            "SELECT id, kind, subject_schedule_id, draft_enc FROM suggestions"
            " WHERE status = 'open' AND kind IN ('schedule', 'schedule_update')"
        )
    ).all():
        draft = crypto.decrypt_json(bytes(row.draft_enc))
        fingerprint = None
        if row.kind == "schedule":
            new = _new_schedule(draft)
        else:
            new = _change(draft, schedules[row.subject_schedule_id])
            if new is None:  # what it asked for is what the schedule now has
                bind.execute(
                    sa.text(
                        "UPDATE suggestions SET status = 'withdrawn', decided_at = now(),"
                        " updated_at = now() WHERE id = :id"
                    ),
                    {"id": row.id},
                )
                continue
            # As ``schedule_changes.propose`` builds it: a change rejected once
            # is not offered again.
            asked = json.dumps(
                [new["current"], new["proposed"]], sort_keys=True, separators=(",", ":")
            )
            fingerprint = (
                f"schedule_update:{row.subject_schedule_id}:"
                f"{crypto.blind_index(asked)}:{uuid.uuid4()}"
            )
        if new != draft:
            bind.execute(
                sa.text(
                    "UPDATE suggestions SET draft_enc = :draft,"
                    " fingerprint = COALESCE(:fingerprint, fingerprint) WHERE id = :id"
                ),
                {"draft": crypto.encrypt_json(new), "fingerprint": fingerprint, "id": row.id},
            )


def upgrade() -> None:
    crypto.ensure_key()
    bind = op.get_bind()
    # A household has tens of schedules, so one read holds them all.
    schedules = {row.id: row for row in bind.execute(sa.text(SCHEDULES))}
    _proposals(schedules)
    columns = ", ".join(f"{key} = :{key}" for key in SETTINGS)
    for row in schedules.values():
        old = {key: getattr(row, key) for key in SETTINGS}
        new, _ = convert(old, row.type, row.statement_close_day)
        if new == old:
            continue
        bind.execute(
            sa.text(f"UPDATE schedules SET {columns} WHERE id = :id"), {**new, "id": row.id}
        )
        by_statement = new["payment_amount"] is not None and row.statement_close_day is not None
        if new["amount_type"] == "fixed" and not by_statement:
            bind.execute(sa.text(RESIZE), {"id": row.id})


def downgrade() -> None:
    # Irreversible: the settings before the conversion are not kept. The
    # converted ones stay; the release before reads every one of them.
    pass
