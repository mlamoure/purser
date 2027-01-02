"""Seed the three Bank feed states in a disposable, initialized server.

Run inside the synthetic app container with the scheduler disabled:
docker exec -i <container> /app/.venv/bin/python - < tests/e2e/bank_feed_fixture.py
"""

from purser import audit, clock, crypto, db, ledger
from purser.feed import links, service
from purser.models import Connection


def seed() -> None:
    with db.get_sessionmaker()() as session:
        connection = Connection(
            provider="simplefin",
            # A closed local port gives the UI a repeatable verification
            # failure without a request leaving the disposable server.
            credential_enc=crypto.encrypt("https://127.0.0.1:1/synthetic"),
            status="active",
            last_fetch_at=clock.ledger_now(),
        )
        session.add(connection)
        session.flush()

        delivered = {
            "id": "harbor-quiet",
            "name": "Harbor Savings",
            "currency": "USD",
            "balance": "0.00",
        }
        candidate = {
            "id": "harbor-new",
            "name": "Harbor Reserve",
            "currency": "USD",
            "balance": "0.00",
        }
        removed = {
            "id": "harbor-old",
            "name": "Harbor Checking",
            "currency": "USD",
            "balance": "0.00",
        }
        bank = {"name": "Harbor Example Bank"}
        connected = {**delivered, "org": bank}
        missing = {**removed, "org": bank}
        historical = service._archive_payload(
            session, connection.id, {"errors": [], "accounts": [missing]}
        )
        current = {"errors": [], "accounts": [connected, {**candidate, "org": bank}]}
        latest = service._archive_payload(session, connection.id, current)
        audit.record(
            session,
            actor_token_id=None,
            action="connection.sync",
            entity_type="connection",
            entity_id=connection.id,
            after={"raw_fetch_id": str(latest.id)},
        )

        for name, path, bank_row, raw, cause in (
            ("Harbor Savings", "assets.harbor_savings", connected, latest, None),
            ("Harbor Checking", "assets.harbor_checking", missing, historical, "account_missing"),
            ("Harbor Cash", "assets.harbor_cash", None, None, None),
        ):
            account = ledger.create_account(
                session,
                name=name,
                path=path,
                type_="checking",
                actor_token_id=None,
            )
            if bank_row and raw:
                listing = links.listing({"errors": [], "accounts": [bank_row]}, complete=True)
                account.connection_id = connection.id
                account.external_id = bank_row["id"]
                account.bank_link_evidence = {
                    **links.fact(listing, bank_row, raw.fetched_at, raw.id),
                    "cause": cause,
                }
            print(f"{name}: {account.id}")
        session.commit()


if __name__ == "__main__":
    seed()
