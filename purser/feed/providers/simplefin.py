"""SimpleFIN behind the provider seam (issue #688, DESIGN §7.1).

What is SimpleFIN's own: the credential (the access URL a setup token is
claimed for, encrypted in ``connections.credential_enc``), the fetch (``GET
/accounts`` through the protocol client in ``purser.feed.simplefin``), the
archived payload's shape (the AccountSet itself, v1 or v2, so its account set
is the payload unchanged) and each row's identity: SimpleFIN's row ids are
unstable and never trusted, so a row is identified by its content.
"""

from datetime import date
from decimal import Decimal
from typing import Any

import httpx

from purser import crypto
from purser.core import ledger as core
from purser.feed import envelope, simplefin
from purser.models import Connection

NAME = "simplefin"


def content_identity(*, external_id: str, on: date, amount: Decimal, description: str) -> str:
    """The stored identity of one row with this content at occurrence 1: what
    ``row_identities`` gives a row with no identical row before it. The feed
    purge recomputes it from a ledger row's own facts (#786), with the raw
    amount or its negation (the mirror, decision 165)."""
    return crypto.keyed_hash(
        core.content_hash(
            external_account_id=external_id, date=on, amount=amount, description=description
        )
    )


def row_identities(sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
    """The stored identity of every transaction in one account's payload, in
    payload order (DESIGN §7.1, decision 68).

    The hash is over the content the bank sent — the raw amount, before any
    ``feed_invert`` (decision 43) — and the n-th row identical to an earlier
    one in this payload is occurrence n, so two same-day charges at one
    merchant for one amount are two rows, not one (#275). Occurrence 1 is
    the identity every row had before the ordinal existed, so history already
    in the ledger keeps its hash; the count restarts in every payload, so a
    re-fetched overlap lands on hashes that already exist.

    ``mirror`` gives each row the identity the same bank line would have with
    the opposite raw amount, occurrence ordinal included (#638, decision
    165). Negating every amount maps identical rows onto identical rows, so
    the ordinals are the same as the plain list's.
    """
    external_id = str(sf_account["id"])
    sign = Decimal(-1) if mirror else Decimal(1)

    def identity(sf_tx: dict[str, Any], occurrence: int = 1) -> str:
        return core.content_hash(
            external_account_id=external_id,
            date=envelope.row_time(sf_tx).date(),
            amount=sign * Decimal(str(sf_tx["amount"])),
            description=str(sf_tx.get("description") or ""),
            occurrence=occurrence,
        )

    transactions = sf_account.get("transactions", [])
    # "Identical" means the same occurrence-1 hash, so the ordinal can never
    # disagree with content_hash about which rows are the same content.
    firsts = [identity(sf_tx) for sf_tx in transactions]
    return [
        # keyed_hash composes the sha256 identity into the hardened form
        # stored in transactions.content_hash (#137); the recipe is unchanged.
        crypto.keyed_hash(first if occurrence == 1 else identity(sf_tx, occurrence))
        for sf_tx, first, occurrence in zip(
            transactions, firsts, core.occurrence_ordinals(firsts), strict=True
        )
    ]


def mirror_identities(sf_account: dict[str, Any]) -> list[str | None]:
    """Each row's mirror identity for the sign-change guard (#638, decision
    165): the content recipe with the raw amount negated. A content identity
    always has a mirror, so no entry is None for SimpleFIN; a provider that
    identifies a row by a stable id has no mirror for it and answers None,
    which the guard passes over (#688)."""
    return list(row_identities(sf_account, mirror=True))


class SimpleFin:
    """The SimpleFIN provider (``purser.feed.providers.Provider``)."""

    name = NAME
    error: type[Exception] = simplefin.SimpleFinError

    def credential(self, connection: Connection) -> str:
        if connection.credential_enc is None:
            raise ValueError("the connection has no access URL")
        return crypto.decrypt(connection.credential_enc)

    def fetch(
        self,
        credential: str,
        *,
        start: date | None,
        end: date | None,
        include_pending: bool = True,
        accounts: list[str] | None = None,
        client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        # Through the module attribute, at call time: the protocol client is
        # the one place a SimpleFIN request is made.
        return simplefin.fetch_accounts(
            credential,
            start=start,
            end=end,
            include_pending=include_pending,
            accounts=accounts,
            client=client,
        )

    def account_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        return payload  # the AccountSet is the account set (envelope reads v1 too)

    def row_identities(self, sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
        return row_identities(sf_account, mirror=mirror)

    def mirror_identities(self, sf_account: dict[str, Any]) -> list[str | None]:
        return mirror_identities(sf_account)


PROVIDER = SimpleFin()
