"""The Import page's test answers are what the API answers (#1127 review):
see tests/import_page_fixtures.py. Set PURSER_WRITE_IMPORT_FIXTURES=1 (or run
scripts/export_import_page_fixtures.py) to rewrite them."""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests import import_page_fixtures as fixtures
from tests.conftest import PinnedClock
from tests.test_quicken_investments import History, _headers


@pytest.fixture
def fixed_day(pinned_clock: PinnedClock) -> None:
    """One ledger day for every recording, set before the file is built."""
    pinned_clock.set(fixtures.DAY)


def test_the_page_fixtures_are_what_the_api_answers(
    fixed_day: None, admin_client: TestClient, tmp_path: Path
) -> None:
    history = History(tmp_path)
    member = _headers(admin_client, ["read", "write"])
    wanted = fixtures.files(fixtures.record(admin_client, history.path, member))
    if os.environ.get("PURSER_WRITE_IMPORT_FIXTURES"):
        fixtures.OUT.mkdir(parents=True, exist_ok=True)
        for name, text in wanted.items():
            (fixtures.OUT / name).write_text(text, encoding="utf-8")
    for name, text in wanted.items():
        path = fixtures.OUT / name
        assert path.exists(), f"{path} is missing: run scripts/export_import_page_fixtures.py"
        assert path.read_text(encoding="utf-8") == text, (
            f"{path} is not what the API answers now: run scripts/export_import_page_fixtures.py"
        )
