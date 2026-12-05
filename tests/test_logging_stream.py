"""Log lines go to the sys.stdout of the moment (purser.logging).

A CLI run under a test runner configures logging while sys.stdout is the
runner's buffer, which the runner closes afterwards. With the stream fixed at
configuration, every cached logger then failed on the closed buffer ("I/O
operation on closed file") in whatever test ran next. Synthetic only."""

import io
import json
import sys

import pytest
import structlog

from purser.logging import configure_logging


def test_a_log_line_after_the_configuring_stream_closed_goes_to_stdout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", runner_stdout)
    configure_logging("INFO")
    log = structlog.get_logger("purser.test.stream")
    log.info("while the runner holds stdout")
    assert "while the runner holds stdout" in runner_stdout.getvalue()
    monkeypatch.undo()
    runner_stdout.close()
    log.info("after the runner closed its stdout")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(line)["event"] == "after the runner closed its stdout"
    configure_logging("INFO")
