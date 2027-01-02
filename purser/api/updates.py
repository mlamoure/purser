"""Read the cached server release check. This route never contacts GitHub."""

from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

import purser
from purser import inert, updates
from purser.admin.auth import AdminToken
from purser.api.disclosure import disclose
from purser.db import DbSession
from purser.live.topics import SETTINGS, live
from purser.models import AppSetting
from purser.privacy import NOTHING

router = APIRouter(prefix="/updates", tags=["updates"])


class AvailableUpdate(BaseModel):
    version: str
    url: str


class UpdatesOut(BaseModel):
    installed_version: str
    checks_enabled: bool
    last_checked_at: datetime | None
    available: AvailableUpdate | None


@router.get("", dependencies=[disclose(NOTHING)])
@live(SETTINGS)
def get_updates(_: AdminToken, session: DbSession) -> UpdatesOut:
    """Report the server version and any newer stable release (admin only)."""
    enabled = updates.checks_enabled(session)
    state = session.get(AppSetting, updates.STATE_KEY)
    available = None
    result = state.value if state is not None else None
    if enabled and not inert.active() and result is not None:
        version = updates.available_version(purser.__version__, result["latest"])
        if version is not None:
            available = AvailableUpdate(version=version, url=updates.release_notes_url(version))
    return UpdatesOut(
        installed_version=purser.__version__,
        checks_enabled=enabled,
        last_checked_at=state.updated_at if state is not None else None,
        available=available,
    )
