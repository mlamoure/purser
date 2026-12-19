"""The per-test time limit (#1444): a hang fails its test at the limit, with a
traceback ending where it stopped, and the run goes on.

The hangs run in a child pytest (``pytester``) with a one-second limit, so
this file takes seconds and never holds the suite."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

HANGING_TESTS = """
import threading

from hypothesis import given, settings, strategies as st


def test_waits_forever():
    threading.Event().wait()


@settings(deadline=None, database=None)
@given(st.integers(min_value=0, max_value=100))
def test_a_property_that_waits_forever_on_some_examples(n):
    # Hypothesis replays a failing example to shrink and report it: a timeout
    # it caught would hang again in the replay, with the alarm already spent.
    if n > 10:
        threading.Event().wait()


def test_a_neighbour():
    assert True
"""


def test_a_hang_fails_at_the_limit_and_the_run_goes_on(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makepyfile(test_hangs=HANGING_TESTS)

    result = pytester.runpytest_subprocess(
        "-p",
        "tests.timeouts",
        "--timeout=1",
        "--timeout-method=signal",
        "-p",
        "no:xdist",
        timeout=60,
    )

    result.assert_outcomes(passed=1, failed=2)
    result.stdout.fnmatch_lines(
        [
            "*TestTimeout: test_hangs.py::test_waits_forever ran past its 1s limit (#1444)",
            "*TestTimeout: test_hangs.py::test_a_property_that_waits_forever_on_some_examples"
            " ran past its 1s limit (#1444)",
        ],
        consecutive=False,
    )
    # The traceback runs through the line the test was stuck on.
    result.stdout.fnmatch_lines(
        [">       threading.Event().wait()", "test_hangs.py:7: *"], consecutive=False
    )
