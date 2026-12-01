"""Which build of Purser this is (issue #951).

Every build of a release reports the same version, so the version alone
cannot tell an operator whether the code they tested is the code that runs.
The image build stamps the commit it was built from and when
(``PURSER_BUILD_COMMIT``, ``PURSER_BUILD_TIME``: Docker build arguments the
image keeps as environment variables, and the image's
``org.opencontainers.image.revision`` / ``created`` labels). ``GET /healthz``
and ``purser --version`` report them beside the version. A build that did not
pass them (a plain ``docker build``, a source checkout) reports ``unknown``.

Neither is a setting for operators to change: they describe the image.
Nothing here is secret.
"""

from __future__ import annotations

import os
import re

import purser

UNKNOWN = "unknown"
# A commit is a hex object name; a build time an ISO 8601 stamp. Anything
# else (an unset or mistyped build argument) reads as unknown rather than
# being echoed back.
_COMMIT = re.compile(r"^[0-9a-f]{7,64}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def commit() -> str:
    """The commit the image was built from, or ``unknown``."""
    value = os.environ.get("PURSER_BUILD_COMMIT", "").strip().lower()
    return value if _COMMIT.match(value) else UNKNOWN


def built_at() -> str:
    """When the image was built (ISO 8601, UTC), or ``unknown``."""
    value = os.environ.get("PURSER_BUILD_TIME", "").strip()
    return value if _TIME.match(value) else UNKNOWN


def info() -> dict[str, str]:
    """The version, the commit and the build time."""
    return {"version": purser.__version__, "commit": commit(), "built_at": built_at()}


def line() -> str:
    """One line for ``purser --version``."""
    return f"purser {purser.__version__} (commit {commit()}, built {built_at()})"
