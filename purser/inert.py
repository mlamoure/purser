"""A copy started inert (#813, decision 200).

``PURSER_INERT=true`` starts a Purser that makes no outbound call: a restored
backup, or a copy to rehearse an import on, beside the live instance. Its
scheduler and worker run no job, and every kind of outbound call refuses at
its lowest request function with :class:`InertError` (REST 409, code
``inert``). The web app, the API, reads and hand edits work as usual; the
OIDC sign-in is the one outbound call kept, so a person can sign in to the
copy.

The guarded calls, one per kind, each calling :func:`refuse` first:

- bank feeds: ``feed.simplefin.claim_access_url`` and ``fetch_accounts``
  (SimpleFIN), ``feed.plaid.request`` (every Plaid call);
- price providers: ``TiingoProvider.closes`` and ``EodhdProvider.closes``;
- the AI provider: ``ai_providers._request`` (every request, ``_post`` included);
- server release checks: ``updates._request_latest``;
- admin webhooks: ``webhooks._post``;
- MCP event subscriptions: ``event_subscriptions.post``.

Two halves to the rule (decision 200): a new kind of outbound call calls
:func:`refuse` the same way, AND no caller above it may swallow the refusal
or write first. A caller that catches broadly lets :class:`InertError`
through (``prices._ask``, ``prices.probe_provider``); a caller that writes
before it sends refuses at its entry instead (``webhooks.send_test`` before
the test's slot, ``webhooks.run_cycle`` before any fan-out or attempt,
``ai_providers.check_connection`` before the host name is resolved). The
categorize pass treats the refusal as a provider that is down: its AI step is
off and its rule and memory steps run for every row. The one deliberate
exception is the best-effort "terminated" notice when an event subscription
ends (``event_subscriptions.send_terminated``): its failure was always
ignored, so on an inert copy the notice is skipped silently and the
subscription still ends.
"""

from purser.config import get_settings

CODE = "inert"
MESSAGE = (
    "This Purser was started inert (PURSER_INERT=true): it makes no outbound call. Bank "
    "feeds, prices, the AI provider, webhooks and event deliveries are off. Restart it "
    "without PURSER_INERT to do this."
)


class InertError(Exception):
    """An outbound call on a copy started inert. Not a ``LedgerError``: a
    route that words ledger refusals as 422 lets it through to the one
    handler that answers 409 ``inert``. It is never recorded as a failed call
    (a connection's error status, a delivery's attempt, a failed price): the
    callers that catch broadly let it through, and those that write before
    they send refuse first (the module docstring lists both)."""

    code = CODE

    def __init__(self) -> None:
        super().__init__(MESSAGE)


def active() -> bool:
    """Whether this process was started inert."""
    return get_settings().inert


def refuse() -> None:
    """Raise :class:`InertError` when started inert; nothing otherwise."""
    if active():
        raise InertError()
