"""Rewrite the Import page's test answers (frontend/src/test/import-fixtures/)
from the API itself: runs tests/test_import_page_fixtures.py with
PURSER_WRITE_IMPORT_FIXTURES=1 (it needs the test Postgres, as every test)."""

import os
import subprocess
import sys

if __name__ == "__main__":
    env = {**os.environ, "PURSER_WRITE_IMPORT_FIXTURES": "1"}
    sys.exit(
        subprocess.call(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:xdist",
                "tests/test_import_page_fixtures.py",
            ],
            env=env,
        )
    )
