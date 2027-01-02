"""Server release checks use only a synthetic GitHub transport."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import purser
from purser import inert, updates
from purser.config import get_settings
from purser.models import AuditLog
from tests.conftest import PinnedClock, now


def _release(tag: str = "v2026.12.10", **fields: Any) -> httpx.Response:
    payload = {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "html_url": "https://example.invalid/untrusted",
    }
    return httpx.Response(200, json=payload | fields)


@pytest.fixture
def github(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[httpx.Request], list[httpx.Response | Exception]]:
    requests: list[httpx.Request] = []
    replies: list[httpx.Response | Exception] = []
    client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    return requests, replies


@pytest.mark.parametrize(
    ("tag", "fields"),
    [
        ("v2027.1.0", {"draft": True}),
        ("v2027.1.0", {"prerelease": True}),
        ("v2027.1.0-rc.1", {}),
        ("2027.1.0", {}),
        ("v2027.01.0", {}),
        ("v2027.13.0", {}),
        ("v2027.1.0/extra", {}),
    ],
)
def test_only_stable_calver_is_read(
    github: tuple[list[httpx.Request], list[httpx.Response | Exception]],
    tag: str,
    fields: dict[str, bool],
) -> None:
    _, replies = github
    replies.append(_release(tag, **fields))
    assert anyio.run(updates._request_latest) is None


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (
            lambda: httpx.Response(302, headers={"Location": "https://example.invalid/"}),
            httpx.HTTPError,
        ),
        (lambda: httpx.Response(200, content=b"x" * (128 * 1024 + 1)), ValueError),
        (lambda: httpx.Response(200, content=b"not JSON"), ValueError),
        (lambda: httpx.Response(200, json={"tag_name": "v2027.1.0"}), ValueError),
    ],
)
def test_unusable_responses_are_rejected(
    github: tuple[list[httpx.Request], list[httpx.Response | Exception]],
    reply: Callable[[], httpx.Response],
    error: type[Exception],
) -> None:
    requests, replies = github
    replies.append(reply())
    with pytest.raises(error):
        anyio.run(updates._request_latest)
    assert len(requests) == 1


def test_daily_retry_and_version_comparison_on_read(
    admin_client: TestClient,
    db_session: Session,
    pinned_clock: PinnedClock,
    github: tuple[list[httpx.Request], list[httpx.Response | Exception]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, replies = github
    monkeypatch.setattr(purser, "__version__", "2026.12.9")
    assert admin_client.get("/auth/me").json()["purser_version"] == "2026.12.9"
    assert admin_client.get("/config").json()["values"]["update_checks_enabled"] is True
    assert admin_client.get("/updates").json() == {
        "installed_version": "2026.12.9",
        "checks_enabled": True,
        "last_checked_at": None,
        "available": None,
    }

    replies.append(_release())
    audit_count = select(func.count()).select_from(AuditLog)
    before = db_session.scalar(audit_count)
    updates.check_if_due()
    assert db_session.scalar(audit_count) == before
    [request] = requests
    assert str(request.url) == updates.LATEST_RELEASE_URL
    assert request.headers["user-agent"] == "Purser"
    assert not {"authorization", "cookie", "referer"} & request.headers.keys()
    result = admin_client.get("/updates").json()
    assert datetime.fromisoformat(result["last_checked_at"]) == now()
    assert result["available"] == {
        "version": "2026.12.10",
        "url": "https://github.com/mlamoure/purser/releases/tag/v2026.12.10",
    }

    for installed in ("2026.12.10", "2027.1.0"):
        monkeypatch.setattr(purser, "__version__", installed)
        assert admin_client.get("/updates").json()["available"] is None
    monkeypatch.setattr(purser, "__version__", "2026.12.9")

    pinned_clock.advance(timedelta(hours=23))
    updates.check_if_due()
    assert len(requests) == 1

    pinned_clock.advance(timedelta(hours=1))
    replies.append(httpx.ReadTimeout("synthetic timeout"))
    before = db_session.scalar(audit_count)
    updates.check_if_due()
    assert db_session.scalar(audit_count) == before
    result = admin_client.get("/updates").json()
    assert datetime.fromisoformat(result["last_checked_at"]) == now()
    assert result["available"]["version"] == "2026.12.10"

    monkeypatch.setattr(purser, "__version__", "2026.12.10")
    assert admin_client.get("/updates").json()["available"] is None
    monkeypatch.setattr(purser, "__version__", "2026.12.9")

    updates.check_if_due()
    assert len(requests) == 2
    pinned_clock.advance(timedelta(days=1))
    replies.append(_release("v2026.12.11"))
    updates.check_if_due()
    assert admin_client.get("/updates").json()["available"]["version"] == "2026.12.11"


def test_disabled_and_inert_copies_hide_the_saved_result(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
    github: tuple[list[httpx.Request], list[httpx.Response | Exception]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, replies = github
    replies.append(_release("v9999.1.0"))
    updates.check_if_due()
    assert admin_client.get("/updates").json()["available"] is not None
    pinned_clock.advance(timedelta(days=1))
    response = admin_client.put("/config", json={"update_checks_enabled": False})
    assert response.json()["values"]["update_checks_enabled"] is False
    result = admin_client.get("/updates").json()
    assert result["checks_enabled"] is False and result["available"] is None
    updates.check_if_due()

    assert admin_client.put("/config", json={"update_checks_enabled": True}).status_code == 200
    with monkeypatch.context() as patch:
        patch.setenv("PURSER_INERT", "true")
        get_settings.cache_clear()
        try:
            assert admin_client.get("/updates").json()["available"] is None
            updates.check_if_due()
            with pytest.raises(inert.InertError):
                anyio.run(updates._request_latest)
        finally:
            get_settings.cache_clear()
    assert len(requests) == 1


def test_member_sees_version_without_access_to_updates(admin_client: TestClient) -> None:
    email = "member@example.com"
    created = admin_client.post("/users", json={"email": email, "role": "member"})
    assert created.status_code == 201
    admin_client.cookies.clear()
    assert admin_client.get("/updates").status_code == 401
    reset = admin_client.post(
        "/auth/password/reset",
        json={
            "email": email,
            "code": created.json()["reset_code"],
            "new_password": "demo-member-password",
        },
    )
    assert reset.status_code == 200
    login = admin_client.post(
        "/auth/login", json={"email": email, "password": "demo-member-password"}
    )
    assert login.status_code == 200
    assert admin_client.get("/auth/me").json()["purser_version"] == purser.__version__
    assert admin_client.get("/updates").status_code == 403
