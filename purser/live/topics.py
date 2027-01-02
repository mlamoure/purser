"""What each GET route reads, and what each write changed (issue #1331).

Every GET operation in ``openapi.json`` carries one declaration, put beside
the route's scope with a decorator **under** its ``@router.get(...)``:

    @router.get("/budgets")
    @live(BUDGETS, LEDGER)
    def list_budgets(token: ReadToken, ...): ...

    @router.get("/audit/export")
    @not_live("file download")
    def export_activity(...): ...

``live(*topics)`` makes the route subscribable on ``/live``: a write in any of
those topics re-runs a subscription to it. ``live()`` with no topics is a
read of something that never changes while Purser runs (the build's tool
guide). ``not_live`` is only for file downloads, secrets, redirects and sign-in
steps, and answers that depend on the request itself; a
subscription to such a route is refused. ``tests/test_live_parity.py`` walks
every GET in the generated spec and fails on a route without either.

Topics start coarse (DESIGN §10, decision 318): a route declares every topic
whose writes can change its answer, and narrows only where a measured re-run
is slow. Declaring too many costs a re-run whose unchanged ETag sends
nothing; declaring too few leaves a client showing stale data.

Writes need no declaration: every mutation writes ``audit_log`` (guardrail 5),
and the commit's notice carries the topics of the entity types it audited
(:data:`ENTITY_TOPICS`). An entity type missing from that table refreshes
every topic, so a new writer is never silently missed.
"""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, cast, get_args

from fastapi import FastAPI, routing

Topic = Literal[
    "ledger",
    "schedules",
    "budgets",
    "holdings",
    "settings",
    "agent_requests",
    "feeds",
    "tokens",
    "clock",
]
ALL_TOPICS: frozenset[str] = frozenset(get_args(Topic))

# Named constants, so a declaration reads as a list of words.
LEDGER: Topic = "ledger"  # transactions, accounts, categories, matches, rules, suggestions
SCHEDULES: Topic = "schedules"
BUDGETS: Topic = "budgets"
HOLDINGS: Topic = "holdings"  # positions, lots, awards, prices, captures
SETTINGS: Topic = "settings"  # configuration, agent UI settings, webhooks, event subscriptions
AGENT_REQUESTS: Topic = "agent_requests"  # the queue, threads and agent presence
FEEDS: Topic = "feeds"  # bank connections and Plaid Link sessions
TOKENS: Topic = "tokens"  # users, tokens, sessions and (#1330) grants
# Not a write: re-run every 30 seconds, for reads whose answer moves with time
# alone (agent presence's five-minute window). A new ledger day re-runs every
# subscription whatever it declared.
CLOCK: Topic = "clock"

# Routes reading the financial picture: balances move with transactions,
# investment values with holdings, projections with schedules.
FINANCE: tuple[Topic, ...] = (LEDGER, SCHEDULES, HOLDINGS)
# Reads of the audit trail or the event stream, which any write extends.
WRITES: tuple[Topic, ...] = tuple(topic for topic in get_args(Topic) if topic != CLOCK)

NotLiveReason = Literal[
    "file download",
    "secret",
    "sign-in step, not a read",
    "redirect, not a read",
    "depends on the request",
]

LIVE_ATTRIBUTE = "__purser_live__"
OPENAPI_KEY = "x-purser-live"

# Audit entity types -> the topics a change to them can affect.
ENTITY_TOPICS: dict[str, frozenset[str]] = {
    **dict.fromkeys(
        (
            "transaction",
            "account",
            "match",
            "merge",
            "suggestion",
            "rule",
            "payee",
            "categorize",
            "tag",
        ),
        frozenset({LEDGER}),
    ),
    "schedule": frozenset({SCHEDULES}),
    "budget": frozenset({BUDGETS}),
    # A position event carries its trade cash, so its register rows move too.
    **dict.fromkeys(
        ("position", "lot", "lot_disposition", "award", "award_vest", "holdings_capture"),
        frozenset({HOLDINGS, LEDGER}),
    ),
    **dict.fromkeys(("price", "security", "target_mix"), frozenset({HOLDINGS})),
    **dict.fromkeys(("connection", "plaid_link_session"), frozenset({FEEDS})),
    **dict.fromkeys(("user", "api_token", "oauth_grant"), frozenset({TOKENS})),
    **dict.fromkeys(
        ("event_subscription", "webhook_subscription", "event_callback_request", "event"),
        frozenset({SETTINGS}),
    ),
    # Settings shape many answers (matching windows, the time zone, review
    # options): a configuration change re-runs every write topic.
    "config": frozenset(get_args(Topic)) - {CLOCK},
    "agent_ui": frozenset({SETTINGS, AGENT_REQUESTS}),
    "agent_request": frozenset({AGENT_REQUESTS}),
}


@dataclass(frozen=True)
class LiveSpec:
    topics: frozenset[str]
    not_live: NotLiveReason | None = None

    def openapi(self) -> dict[str, Any]:
        if self.not_live is not None:
            return {"not_live": self.not_live}
        return {"topics": sorted(self.topics)}


Endpoint = TypeVar("Endpoint", bound=Callable[..., Any])


def live(*topics: Topic) -> Callable[[Endpoint], Endpoint]:
    """Declare the topics a GET route reads (its ``/live`` subscriptions)."""
    unknown = set(topics) - ALL_TOPICS
    if unknown:
        raise ValueError(f"unknown live topics: {sorted(unknown)}")

    def mark(endpoint: Endpoint) -> Endpoint:
        setattr(endpoint, LIVE_ATTRIBUTE, LiveSpec(frozenset(topics)))
        return endpoint

    return mark


def not_live(reason: NotLiveReason) -> Callable[[Endpoint], Endpoint]:
    """Mark a GET route that cannot be subscribed to: a file download, a
    secret, a redirect or sign-in step (not a read), or an answer that depends
    on the request itself (its headers or the connecting address)."""
    if reason not in get_args(NotLiveReason):
        raise ValueError(f"not_live is only for {get_args(NotLiveReason)}")

    def mark(endpoint: Endpoint) -> Endpoint:
        setattr(endpoint, LIVE_ATTRIBUTE, LiveSpec(frozenset(), reason))
        return endpoint

    return mark


def topics_for_entities(entity_types: Iterable[str]) -> frozenset[str]:
    found: set[str] = set()
    for entity_type in entity_types:
        topics = ENTITY_TOPICS.get(entity_type)
        if topics is None:
            # A new or general writer (an import, first-run setup): refresh
            # everything rather than miss a change.
            return ALL_TOPICS - {CLOCK}
        found |= topics
    return frozenset(found)


def notice_topics(notice: dict[str, Any]) -> frozenset[str]:
    """The topics one committed notice (decision 284's NOTIFY) touched."""
    kind = notice.get("type")
    if kind in ("request", "summary"):
        return frozenset({AGENT_REQUESTS, *((SETTINGS,) if notice.get("settings") else ())})
    if kind in ("tokens", "access_revoked", "access_rotated"):
        # A revoked token or grant (#1330). The hub rechecks every socket's
        # token from the database on every burst; it never trusts these ids.
        return frozenset({TOKENS})
    topics = notice.get("topics")
    if kind == "changed" and isinstance(topics, list):
        return frozenset(topic for topic in topics if topic in ALL_TOPICS)
    # A bulk notice that outgrew NOTIFY's byte limit, or anything else.
    return ALL_TOPICS - {CLOCK}


def declarations(app: FastAPI) -> Iterator[tuple[str, LiveSpec | None]]:
    """Each GET operation in the app's OpenAPI document and its declaration."""
    for context in routing.iter_route_contexts(app.routes):
        original = context.original_route
        if (
            isinstance(original, routing.APIRoute)
            and original.include_in_schema
            and "GET" in (context.methods or ())
            and context.path_format is not None
        ):
            yield context.path_format, getattr(original.endpoint, LIVE_ATTRIBUTE, None)


def annotate(app: FastAPI, schema: dict[str, Any]) -> dict[str, Any]:
    """Publish each GET's declaration in ``openapi.json`` (``x-purser-live``)
    so a client knows what it can subscribe to without a request."""
    paths = cast(dict[str, dict[str, Any]], schema.get("paths", {}))
    for path, spec in declarations(app):
        operation = paths.get(path, {}).get("get")
        if operation is not None and spec is not None:
            operation[OPENAPI_KEY] = spec.openapi()
    return schema
