"""Bank-feed providers behind one seam (issue #688, DESIGN §7).

A provider is what differs between bank-feed services: how Purser holds the
credential, what one fetch asks the service for, and how the payload it
archives in ``raw_fetches`` reads as an **account set**. Everything else is
shared and provider-blind: archive first, content-hash idempotency,
``feed_start``, ``feed_invert``, rules, payee memory, the pending re-check and
the vanished-pending sweep, transfers, splits, holdings, the drift check, the
true-up, the starting balance, feed health, discovery and mapping all read
the account set.

The account set is SimpleFIN's v2 AccountSet (``purser.feed.envelope`` reads
v1 and v2 alike): a dict with ``accounts`` (each with ``id``, ``name``,
``currency``, ``balance``, ``balance-date``, ``transactions`` and
``holdings``), ``errlist`` and ``connections``. A provider whose payload has
another shape converts it with a pure function of the archived payload, so
``replay-archive`` re-derives its rows the same way. A typed account set waits
for a third provider; a dict touches no reader.

A connection names its provider (``connections.provider``) and every feed
fetch names the provider that made it (``raw_fetches.source``, the same
value). ``envelope.load`` is the one way to read an archived fetch: it
decrypts it and asks the fetch's provider for its account set.

Row identity. A row's identity is the content recipe over what the bank sent
(``simplefin.row_identities``, DESIGN §7.1, decisions 36 and 68). Three row
keys are reserved for a provider that states more than SimpleFIN does, and
nothing reads them yet (#688 slices 2 and 4): ``identity`` (a provider-stable
row id, in place of the content recipe), ``supersedes`` (the pending row a
posted row replaces) and ``movement`` (a share movement). SimpleFIN rows never
carry them. The importer asks the fetch's own provider for row identities
(``row_identities``), so one provider's rows never take another's recipe;
Plaid (slice 1b, holdings only) delivers no rows and refuses any.

The sync schedule around a fetch (45-day pages, the daily fetch budget, the
outage repair, backfill) is written against SimpleFIN's Bridge limits in
``purser.feed.service``; a provider with another sync shape enters there.
Plaid does (``service._sync_plaid``): one bundle per sync, no date window.
"""

from datetime import date
from typing import Any, Protocol

import httpx

from purser.models import Connection, RawFetch


class Provider(Protocol):
    """One bank-feed service."""

    @property
    def name(self) -> str:
        """``connections.provider`` and ``raw_fetches.source`` for it."""
        ...

    @property
    def error(self) -> type[Exception]:
        """What ``fetch`` raises when the service fails or refuses. Its
        message never carries the credential."""
        ...

    def credential(self, connection: Connection) -> str:
        """The connection's credential, decrypted for the moment of a call.
        Never logged, echoed or archived."""
        ...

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
        """One fetch: the payload to archive verbatim, before anything
        interprets it. ``end`` is exclusive; ``accounts`` narrows by external
        id and is advisory."""
        ...

    def account_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The account set of a payload this provider fetched (archived or
        just fetched). Pure: no I/O."""
        ...

    def row_identities(self, sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
        """The stored identity of every transaction row of one account of
        this provider's account set, in order (``mirror``: with the raw amount
        negated, the sign-change guard's lookup). A provider whose rows the
        importer cannot identify yet refuses rows here, so they never reach
        another provider's recipe."""
        ...

    def mirror_identities(self, sf_account: dict[str, Any]) -> list[str | None]:
        """Each row's mirror identity, or None for a row that has none."""
        ...


class UnknownProvider(ValueError):
    """A connection or fetch names no bank-feed provider."""


def get(name: str) -> Provider:
    """The provider called ``name``."""
    from purser.feed.providers import plaid, simplefin

    providers: dict[str, Provider] = {
        simplefin.PROVIDER.name: simplefin.PROVIDER,
        plaid.PROVIDER.name: plaid.PROVIDER,
    }
    try:
        return providers[name]
    except KeyError:
        raise UnknownProvider(f"{name!r} is not a bank-feed provider") from None


def of_connection(connection: Connection) -> Provider:
    return get(connection.provider)


def of_fetch(raw_fetch: RawFetch) -> Provider:
    """The provider that made a feed fetch. A manual import (``qif``,
    ``csv``, ``quicken``) or a capture is not a feed fetch and has none."""
    return get(raw_fetch.source)
