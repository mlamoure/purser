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
(``simplefin.row_identities``, DESIGN §7.1, decisions 36 and 68), or the id a
provider states (the reserved ``identity`` key; ``supersedes`` and
``movement`` are reserved too). The importer asks the fetch's own provider
(``row_identities``), so one provider's rows never take another's recipe.

A sync is the provider's (``Provider.sync``: SimpleFIN pages a window and
repairs outages, Plaid fetches one bundle); ``service.sync_connection`` then
runs the steps every sync shares. The account set's extension keys are named
once, in ``purser.feed.envelope``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from purser.models import Connection, RawFetch

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


@dataclass
class Synced:
    """What a provider's sync archived and imported, before the steps every
    sync shares (``service._finish_sync``)."""

    raw: RawFetch
    payload: dict[str, Any]  # the account set every check reads
    stats: dict[str, Any]
    window_start: date | None
    complete_account_list: bool = False
    accounts_outside_scope: frozenset[str] = frozenset()
    audit: dict[str, Any] = field(default_factory=dict)  # provider facts for the audit row
    result: dict[str, Any] = field(default_factory=dict)  # and for the caller
    # An outage repair (SimpleFIN's, #481), given the sync's feed health.
    repair: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


class Provider(Protocol):
    """One bank-feed service."""

    @property
    def name(self) -> str:
        """``connections.provider`` and ``raw_fetches.source`` for it."""
        ...

    # Where a person fixes a login that needs them (``bridge``: at the
    # service; ``repair``: from Purser), whether a date-range refetch and a
    # backfill apply, and whether a connection is one bank login.
    login_fix: str
    supports_refetch: bool
    one_login: bool

    def sync(
        self, session: "Session", connection: Connection, *, client: httpx.Client | None
    ) -> Synced:
        """Fetch what one sync asks for under the daily limit, archive it
        verbatim and import it; a refusal emits ``sync.failed`` (flushed, not
        committed) and raises ``FeedError``."""
        ...

    def credential(self, connection: Connection) -> str:
        """The connection's credential, decrypted for the moment of a call.
        Never logged, echoed or archived."""
        ...

    def verify_payload(
        self, connection: Connection, *, client: httpx.Client | None
    ) -> tuple[dict[str, Any], bool]:
        """A current account list for this connection, with no historical filters."""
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
