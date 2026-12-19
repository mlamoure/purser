"""Rows that carry bank text, for tests (decision 413).

A row's description is bank text: the bank feed or an imported file writes
it, and no manual write takes one. Tests that need a row with bank text (a
rule that matches it, a privacy canary, a schedule's bank-text match) create
the row through the API and plant the text as an import would have written
it, the state rows made before decision 413 are in too. Synthetic text only.
"""

from typing import Any

from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text

from purser import crypto, db


def plant(tx_id: str, description: str | None) -> None:
    """Write ``description`` on every revision of ``tx_id`` (its public id),
    past the posted guard, as the importer would have written it."""
    with db.get_sessionmaker().begin() as session:
        session.execute(text("SET LOCAL session_replication_role = replica"))
        session.execute(
            text("UPDATE transactions SET description_enc = :d WHERE stable_id = :id"),
            {"d": crypto.encrypt(description) if description else None, "id": tx_id},
        )


def post(client: TestClient, path: str, json: dict[str, Any], **kwargs: Any) -> Response:
    """``client.post(path, json=...)`` with the body's ``description`` planted
    as bank text on the row it creates instead of sent."""
    body = dict(json)
    description = body.pop("description", None)
    resp = client.post(path, json=body, **kwargs)
    if description is not None and resp.status_code in (200, 201):
        made = resp.json()
        plant(str(made.get("id") or made.get("transaction_id")), description)
    return resp


def create(
    *,
    account: str,
    category: str,
    amount: str,
    date: str,
    status: str = "posted",
    payee: str | None = None,
    description: str | None = None,
    **_: Any,
) -> str:
    """A row an import wrote with ``description`` as its bank text, through
    the ledger as the importer writes one (its events emitted the same way).
    Returns its public id."""
    from datetime import date as date_type
    from decimal import Decimal

    from purser import ledger
    from purser.core import ledger as core

    with db.get_sessionmaker().begin() as session:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=category,
            amount=Decimal(amount),
            date=date_type.fromisoformat(date),
            payee_name=payee,
            description=description,
            requested_status=core.Status(status),
            origin=core.Origin.IMPORT,
            token=None,
        )
        return str(tx.stable_id)
