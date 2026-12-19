"""The per-process cache of runtime settings (appsettings, #1435 review).

A read that began before ``invalidate()`` may hold rows from before the
write that invalidation announces: it answers its own caller but never
becomes the cached copy, or the process would serve the old settings for
the rest of the TTL.
"""

import pytest
from sqlalchemy.orm import Session

from purser import appsettings
from purser.models import AppSetting


def test_a_read_overtaken_by_an_invalidation_is_not_cached(
    clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(AppSetting(key=appsettings.TRANSFER_WINDOW_KEY, value=3))
    db_session.commit()
    appsettings.invalidate()
    original = appsettings._decode
    overtaken: list[bool] = []

    def decode(row: AppSetting) -> object:
        if not overtaken:
            # A notice of another process's write arrives mid-read.
            overtaken.append(True)
            appsettings.invalidate()
        return original(row)

    monkeypatch.setattr(appsettings, "_decode", decode)
    assert appsettings.overrides()[appsettings.TRANSFER_WINDOW_KEY] == 3
    assert appsettings._cache is None
    # The next read, after the invalidation, is cached as before.
    assert appsettings.overrides()[appsettings.TRANSFER_WINDOW_KEY] == 3
    assert appsettings._cache is not None


def test_only_a_settings_notice_drops_the_copy(clean_db: None, db_session: Session) -> None:
    """A serve process drops its copy when a write that can change settings
    is announced (decision 376), and keeps it for ledger writes, which
    would otherwise cost every request after them a settings read."""
    import time

    from fastapi.testclient import TestClient

    from purser.agent_ui.live_listener import publish
    from purser.api.app import create_app

    def announced(topic: str) -> int:
        before = appsettings._generation
        publish(db_session, {"type": "changed", "topics": [topic], "bulk": True})
        db_session.commit()
        deadline = time.monotonic() + 2
        while appsettings._generation == before and time.monotonic() < deadline:
            time.sleep(0.02)
        return appsettings._generation - before

    with TestClient(create_app()):
        time.sleep(0.3)  # the hub's listener is up
        assert announced("settings") >= 1
        assert announced("ledger") == 0
