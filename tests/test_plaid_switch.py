"""Plaid ships switched off (#1030): PURSER_PLAID_ENABLED, off by default.

Off, every /plaid route answers 404 with one sentence, for every caller and
before anything else runs; nothing Plaid-related is written; GET /config
tells the UI it is off; the CLI's token rotation refuses. On, the routes
answer as before (tests/test_plaid_link.py covers them with it on)."""

import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser.api.plaid import UNAVAILABLE
from tests.plaid_fake import plaid_enabled  # noqa: F401 (fixture)

SOME_ID = str(uuid.UUID(int=1))
# The nine routes of purser/api/plaid.py, each with a body it would accept.
ROUTES = [
    ("GET", "/plaid", None),
    ("PUT", "/plaid/keys", {"client_id": "c", "secret": "s", "environment": "sandbox"}),
    ("DELETE", "/plaid/keys", None),
    ("POST", "/plaid/keys/test", None),
    ("POST", "/plaid/links", {"purpose": "new", "confirm": True}),
    ("GET", f"/plaid/links/{SOME_ID}", None),
    ("POST", f"/plaid/links/{SOME_ID}/poll", None),
    ("POST", f"/plaid/connections/{SOME_ID}/remove", {"confirm": True}),
    ("POST", f"/plaid/connections/{SOME_ID}/rotate-token", {"confirm": True}),
]
COUNTS = (
    "SELECT (SELECT count(*) FROM audit_log), (SELECT count(*) FROM app_settings),"
    " (SELECT count(*) FROM plaid_items), (SELECT count(*) FROM plaid_link_sessions),"
    " (SELECT count(*) FROM connections)"
)


def _admin_token(client: TestClient) -> dict[str, str]:
    minted = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write", "admin"]})
    assert minted.status_code == 201, minted.text
    return {"Authorization": f"Bearer {minted.json()['token']}"}


def test_the_routes_all_have_a_case() -> None:
    from purser.api.plaid import router

    def shape(path: str) -> str:
        return re.sub(r"\{[^}]+\}", "{}", path)

    served = {(m, shape(r.path)) for r in router.routes for m in r.methods}  # type: ignore[attr-defined]
    assert served == {(m, p.replace(SOME_ID, "{}")) for m, p, _ in ROUTES}
    assert len(served) == 9


def test_off_every_route_answers_404_and_writes_nothing(
    admin_client: TestClient, db_session: Session
) -> None:
    token = _admin_token(admin_client)
    before = db_session.execute(text(COUNTS)).one()
    for method, path, body in ROUTES:
        for headers in ({}, token):  # the admin's browser session, then an admin token
            r = admin_client.request(method, path, json=body, headers=headers)
            assert r.status_code == 404, (method, path, r.text)
            assert r.json() == {"detail": UNAVAILABLE}
    assert db_session.execute(text(COUNTS)).one() == before


def test_off_the_refusal_is_the_same_without_a_sign_in(client: TestClient) -> None:
    """Chosen: the switch is checked before authentication, so a caller with
    no credentials gets the same 404 and learns only what the release says."""
    for method, path, body in ROUTES:
        r = client.request(method, path, json=body)
        assert (r.status_code, r.json()) == (404, {"detail": UNAVAILABLE}), (method, path)


def test_off_the_ui_flag_is_false(admin_client: TestClient) -> None:
    assert admin_client.get("/config").json()["plaid_enabled"] is False


@pytest.mark.usefixtures("plaid_enabled")
def test_on_the_routes_answer_as_before(admin_client: TestClient) -> None:
    assert admin_client.get("/config").json()["plaid_enabled"] is True
    r = admin_client.get("/plaid")
    assert r.status_code == 200, r.text
    assert r.json()["configured"] is False
    # Authentication runs again once the switch lets the request through.
    admin_client.post("/auth/logout")
    assert admin_client.get("/plaid").status_code == 401


def test_off_the_cli_rotation_refuses() -> None:
    from typer.testing import CliRunner

    from purser.cli import app

    result = CliRunner().invoke(app, ["admin", "rotate-plaid-tokens"])
    assert result.exit_code == 1
    assert UNAVAILABLE in result.output
