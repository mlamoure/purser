"""REST and ``/live`` stay in parity by construction (issue #1331).

Every GET operation in the OpenAPI document declares the topics it reads, or
is marked not live (a file download, a secret, a redirect). A new GET route
without either fails here: add ``@live(...)`` under its ``@router.get(...)``
(``purser/live/topics.py`` explains how to choose the topics).
"""

import re
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from purser.live import topics
from purser.live.topics import ALL_TOPICS, ENTITY_TOPICS, OPENAPI_KEY

ROOT = Path(__file__).resolve().parent.parent

# Reviewed: a new not-live mark is a decision, not a convenience.
NOT_LIVE = {
    "/.well-known/oauth-authorization-server": "depends on the request",
    "/oauth/authorize": "sign-in step, not a read",
    "/oauth/authorize/request": "sign-in step, not a read",
    "/agent-ui/icon.svg": "file download",
    "/audit/export": "file download",
    "/auth/encryption-key": "secret",
    "/auth/oidc/callback": "sign-in step, not a read",
    "/auth/oidc/login": "sign-in step, not a read",
    "/config/network": "depends on the request",
    "/connect": "depends on the request",
    "/investments/tax/sales.csv": "file download",
    "/source": "redirect, not a read",
}


def _spec() -> dict[str, Any]:
    from purser.api.app import create_app

    spec: dict[str, Any] = create_app().openapi()
    return spec


def test_every_get_declares_its_topics_or_is_marked_not_live(migrated_engine: Engine) -> None:
    """Takes migrated_engine for the encryption key create_app needs."""
    spec = _spec()
    gets = {path: ops["get"] for path, ops in spec["paths"].items() if "get" in ops}
    assert gets
    undeclared = sorted(path for path, op in gets.items() if OPENAPI_KEY not in op)
    assert not undeclared, (
        "GET routes need @live(<topics>) or @not_live(<reason>) under their @router.get "
        f"(purser/live/topics.py): {undeclared}"
    )
    not_live = {
        path: op[OPENAPI_KEY]["not_live"]
        for path, op in gets.items()
        if "not_live" in op[OPENAPI_KEY]
    }
    assert not_live == NOT_LIVE
    for path, op in gets.items():
        declared = op[OPENAPI_KEY]
        if "topics" in declared:
            assert set(declared["topics"]) <= ALL_TOPICS, path


def test_the_checked_in_spec_publishes_the_declarations(migrated_engine: Engine) -> None:
    import json

    checked_in = json.loads((ROOT / "frontend" / "openapi.json").read_text())
    for path, ops in _spec()["paths"].items():
        if "get" in ops:
            assert checked_in["paths"][path]["get"][OPENAPI_KEY] == ops["get"][OPENAPI_KEY], path


def test_every_audited_entity_type_names_its_topics() -> None:
    """A change's notice carries the topics of the entity types it audited.
    An unknown type refreshes everything (safe, but wasteful): name it."""
    literals: set[str] = set()
    for source in (ROOT / "purser").rglob("*.py"):
        literals |= set(re.findall(r'entity_type="([a-z_]+)"', source.read_text()))
    # "system" is a general writer (imports, first-run setup): every topic.
    # "series" names a read's call row, never a change.
    assert literals - set(ENTITY_TOPICS) == {"system", "series"}


def test_notice_topics() -> None:
    writes = ALL_TOPICS - {topics.CLOCK}
    assert topics.topics_for_entities(["transaction", "budget"]) == {"ledger", "budgets"}
    assert topics.topics_for_entities(["system"]) == writes
    assert topics.topics_for_entities(["a_new_writer"]) == writes
    assert topics.notice_topics({"type": "changed", "topics": ["holdings"]}) == {"holdings"}
    assert topics.notice_topics({"type": "changed", "bulk": True}) == writes
    assert topics.notice_topics({"type": "request", "id": "x"}) == {"agent_requests"}
    assert topics.notice_topics({"type": "summary", "settings": True}) == {
        "agent_requests",
        "settings",
    }
    assert topics.notice_topics({"type": "tokens"}) == {"tokens"}
    assert topics.notice_topics({"type": "access_revoked", "grant_ids": []}) == {"tokens"}
    assert topics.notice_topics({"type": "access_rotated", "token_ids": []}) == {"tokens"}
    # A configuration change can move any answer.
    assert topics.topics_for_entities(["config"]) == writes
    # A position event carries its trade cash.
    assert topics.topics_for_entities(["position"]) == {"holdings", "ledger"}
