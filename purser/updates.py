"""Daily server release check, shared by the worker and API through PostgreSQL."""

import json
import re
from datetime import timedelta

import anyio
import httpx
from sqlalchemy.orm import Session

from purser import clock, inert
from purser.appsettings import UPDATE_CHECKS_KEY
from purser.db import get_sessionmaker
from purser.logging import get_logger
from purser.models import AppSetting

log = get_logger(__name__)
LATEST_RELEASE_URL = "https://api.github.com/repos/mlamoure/purser/releases/latest"
_RELEASE_NOTES = "https://github.com/mlamoure/purser/releases/tag/v"
STATE_KEY = "server_release_check"
_INTERVAL = timedelta(days=1)
_TIMEOUT = 5
_MAX_BYTES = 128 * 1024
_CALVER = re.compile(r"([0-9]{4})\.([1-9]|1[0-2])\.(0|[1-9][0-9]*)")


def checks_enabled(session: Session) -> bool:
    setting = session.get(AppSetting, UPDATE_CHECKS_KEY)
    return setting is None or setting.value is True


def _version(value: str) -> tuple[int, int, int, str] | None:
    match = _CALVER.fullmatch(value)
    if match is None:
        return None
    year, month, patch = match.groups()
    # The patch has no leading zeros. Length and then digits compare it
    # numerically without converting an untrusted, arbitrarily large integer.
    return int(year), int(month), len(patch), patch


def available_version(installed: str, latest: str | None) -> str | None:
    current = _version(installed)
    candidate = _version(latest) if latest is not None else None
    if current is not None and candidate is not None and candidate > current:
        return latest
    return None


def release_notes_url(version: str) -> str:
    return _RELEASE_NOTES + version


async def _request_latest() -> str | None:
    inert.refuse()
    with anyio.fail_after(_TIMEOUT):
        async with (
            httpx.AsyncClient(
                timeout=_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                headers={
                    "User-Agent": "Purser",
                    "Accept": "application/vnd.github+json",
                    "Accept-Encoding": "identity",
                },
            ) as http,
            http.stream("GET", LATEST_RELEASE_URL) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("unexpected response encoding")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_BYTES:
                    raise ValueError("release response exceeds the size limit")
                body.extend(chunk)

    data = json.loads(body)
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("tag_name"), str)
        or not isinstance(data.get("draft"), bool)
        or not isinstance(data.get("prerelease"), bool)
    ):
        raise ValueError("invalid release response")
    tag = data["tag_name"]
    if data["draft"] or data["prerelease"] or not tag.startswith("v"):
        return None
    version = tag[1:]
    return version if _version(version) is not None else None


def check_if_due() -> None:
    """The scheduler wakes shortly after startup and polls for a due check.

    Both a success and a failure start a new 24-hour wait, across restarts.
    A failed check keeps the last valid answer available to readers. The
    scheduler writes only the cached result and retry timestamp.
    """
    if inert.active():
        return
    with get_sessionmaker()() as session:
        if not checks_enabled(session):
            return
        state = session.get(AppSetting, STATE_KEY)
        now = clock._utc_now()
        if state is not None and now - state.updated_at < _INTERVAL:
            return
        try:
            latest = anyio.run(_request_latest)
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            log.warning("server release check failed", error=type(exc).__name__)
            previous = state.value if state is not None else None
            latest = previous["latest"] if previous is not None else None

        if state is None:
            state = AppSetting(key=STATE_KEY)
            session.add(state)
        state.value = {"latest": latest}
        state.updated_at = now
        session.commit()
