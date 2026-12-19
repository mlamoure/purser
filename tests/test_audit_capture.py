"""REST read/write call-row capture (issue #122): the AuditMiddleware matrix."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser.models import AuditLog


def _call_rows(session: Session, kind: str | None = None) -> list[AuditLog]:
    stmt = select(AuditLog).where(AuditLog.kind.in_(["read", "write"]))
    if kind:
        stmt = select(AuditLog).where(AuditLog.kind == kind)
    return list(session.execute(stmt.order_by(AuditLog.at)).scalars())


def test_authenticated_get_writes_read_call_row(
    admin_client: TestClient, db_session: Session
) -> None:
    resp = admin_client.get("/accounts", params={"include_balances": "true"})
    assert resp.status_code == 200

    rows = _call_rows(db_session, "read")
    assert len(rows) == 1
    row = rows[0]
    assert row.action == "GET /accounts"
    assert row.entity_type == "account"
    assert row.actor_token_id is not None
    assert row.request_id is not None
    assert row.detail is not None
    assert row.detail["method"] == "GET"
    assert row.detail["path"] == "/accounts"
    assert row.detail["status"] == 200
    assert row.detail["rows"] == 0  # clean instance: empty account list
    assert row.detail["query"] == {"include_balances": "true"}
    assert "ms" in row.detail


def test_unauthenticated_and_public_requests_produce_nothing(
    clean_db: None, client: TestClient, db_session: Session
) -> None:
    assert client.get("/accounts").status_code == 401
    assert client.get("/auth/setup/status").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/llms.txt").status_code == 200
    assert _call_rows(db_session) == []


def test_forbidden_requests_are_logged(admin_client: TestClient, db_session: Session) -> None:
    minted = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()
    resp = admin_client.get("/audit", headers={"Authorization": f"Bearer {minted['token']}"})
    assert resp.status_code == 403

    denied = [
        r
        for r in _call_rows(db_session, "read")
        if r.actor_token_id == uuid.UUID(minted["id"]) and r.detail["path"] == "/audit"
    ]
    assert len(denied) == 1
    assert denied[0].detail["status"] == 403


def test_write_call_row_shares_request_id_with_change_rows(
    admin_client: TestClient, db_session: Session
) -> None:
    resp = admin_client.put("/config", json={"auto_match": "recommend"})
    assert resp.status_code == 200

    calls = [r for r in _call_rows(db_session, "write") if r.action == "PUT /config"]
    assert len(calls) == 1
    call = calls[0]
    assert call.detail["status"] == 200
    changes = list(
        db_session.execute(
            select(AuditLog).where(AuditLog.kind == "change", AuditLog.action == "config.update")
        ).scalars()
    )
    assert len(changes) == 1
    assert changes[0].request_id == call.request_id


def test_entity_id_captured_from_single_uuid_path_param(
    admin_client: TestClient, db_session: Session
) -> None:
    minted = admin_client.post("/tokens", json={"name": "temp", "scopes": ["read"]}).json()
    assert admin_client.delete(f"/tokens/{minted['id']}").status_code in (200, 204)

    deletes = [r for r in _call_rows(db_session, "write") if "DELETE /tokens" in r.action]
    assert len(deletes) == 1
    assert deletes[0].entity_id == uuid.UUID(minted["id"])
    assert deletes[0].detail["path"] == "/tokens/{token_id}"


def test_audit_failure_never_fails_the_request(
    admin_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser import audit

    def boom(**_: object) -> None:
        raise RuntimeError("audit exploded")

    monkeypatch.setattr(audit, "record_call", boom)
    resp = admin_client.get("/accounts")
    assert resp.status_code == 200


def test_call_row_is_built_off_the_event_loop(
    admin_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsing and walking a response body for its call row grows with the
    response; on the event loop it held up every other request of the
    process while it ran (#1435). It runs in the worker thread instead."""
    import asyncio

    from purser import sharing

    original = sharing.summarize
    on_loop: list[bool] = []

    def watched(value: object, **kwargs: object) -> dict[str, object]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return original(value, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sharing, "summarize", watched)
    assert admin_client.get("/accounts").status_code == 200
    assert on_loop == [False]
    assert len(_call_rows(db_session, "read")) == 1


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b'[{"payee": "Example Store", "amount": "-12.50", "date": "2026-01-02"}]',
        b'{"items": [{"description": "Example memo"}], "total": 1, "has_more": false}',
        b'{"items": [], "other": []}',
        b'"just a string"',
        b'"[1, 2]"',
        b"42",
        b"null",
        b"not json",
        b"\xff\xfe broken",
    ],
)
def test_one_parse_summarizes_and_counts_as_the_bytes_did(body: bytes) -> None:
    """The call row reads one parse of the body (#1435); its sharing
    summary, privacy payload and row count are what the bytes gave."""
    import json

    from purser import sharing
    from purser.api import middleware

    parsed = middleware._parse(body)
    source = middleware._summary_source(body, parsed)
    once = sharing.summarize(source, requested={"account": "assets.example"})
    again = sharing.summarize(body, requested={"account": "assets.example"})
    once.pop("captured_at")
    again.pop("captured_at")
    assert once == again
    assert sharing.payload(source) == sharing.payload(body)

    try:
        reparsed = json.loads(body)
    except ValueError:
        expected = None
    else:
        expected = (
            len(reparsed)
            if isinstance(reparsed, list)
            else len(lists[0])
            if isinstance(reparsed, dict)
            and len(lists := [v for v in reparsed.values() if isinstance(v, list)]) == 1
            else None
        )
    assert middleware._row_count(body, parsed) == (expected if body else None)
