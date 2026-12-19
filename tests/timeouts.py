"""The per-test time limit's signal handler (#1444).

pytest-timeout (configured in pyproject.toml) arms SIGALRM for each test,
fixtures included, and by default calls ``pytest.fail`` when it fires.
Hypothesis treats ``pytest.fail`` as a failing example and runs it again to
shrink and report it; the alarm has already fired, so a test that hangs
inside a property (``reset_db`` at the top of each example, say: #1419) hangs
again in the replay, with nothing left to stop it. This plugin raises
``TestTimeout`` instead, a ``BaseException`` that Hypothesis lets through: the
test fails with a traceback ending where it was stuck, and the run goes on.

The ``thread`` method (``--timeout-method=thread``) is left to the plugin:
it ends the whole process, which under xdist crashes the worker and loses
the traceback.
"""

import signal
import sys
import threading
import traceback
from typing import Any

import pytest


class TestTimeout(BaseException):  # a BaseException on purpose: see above
    """A test ran past its time limit."""

    __test__ = False  # not a test class, whatever its name


def _other_threads() -> str:
    """The stacks of the process's other threads: a hang in the main thread
    is often a wait on one of them (a TestClient portal, a worker). An xdist
    worker's own message reader is left out; it is in every worker."""
    me = threading.get_ident()
    names = {t.ident: t.name for t in threading.enumerate()}
    stacks = []
    for ident, frame in sys._current_frames().items():
        stack = traceback.format_stack(frame)
        if ident == me or "execnet" in stack[0]:
            continue
        stacks.append(f"--- thread {names.get(ident, ident)}\n{''.join(stack)}")
    return "\n".join(stacks)


@pytest.hookimpl
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> bool | None:
    if (
        settings.method != "signal"
        or not hasattr(signal, "SIGALRM")
        or threading.current_thread() is not threading.main_thread()
    ):
        return None  # pytest-timeout's own timer

    def on_alarm(signum: int, frame: object) -> None:
        others = _other_threads()
        raise TestTimeout(
            f"{item.nodeid} ran past its {settings.timeout:g}s limit (#1444)"
            + (f"\nOther threads:\n{others}" if others else "")
        )

    def cancel() -> None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)

    # pytest-timeout's own cancel hook calls this when the test ends.
    item.cancel_timeout = cancel  # type: ignore[attr-defined]
    signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, settings.timeout)
    return True
