"""Log lines go to the sys.stdout of the moment (purser.logging).

A CLI run under a test runner configures logging while sys.stdout is the
runner's buffer, which the runner closes afterwards. With the stream fixed at
configuration, every cached logger then failed on the closed buffer ("I/O
operation on closed file") in whatever test ran next. Synthetic only."""

import io
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from sqlalchemy import Engine
from typer.testing import CliRunner

from purser.config import get_settings
from purser.logging import configure_logging
from tests import quicken_dataset as dataset
from tests.conftest import TEST_ENCRYPTION_KEY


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


# ---------------------------------------------------------------------------
# #1223: a one-shot command's log lines go to stderr; serve and worker log to
# stdout
# ---------------------------------------------------------------------------


def test_a_json_command_prints_only_its_answer_on_stdout(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`import-quicken --json` with log lines written while it runs, from
    structlog and from the stdlib (alembic's lines are stdlib ones): stdout is
    one JSON document and the lines are on stderr."""
    from purser import cli

    # pytest's own capture handlers sit on the root logger, which would keep
    # configure_logging from installing its handler; start from none.
    monkeypatch.setattr(logging.root, "handlers", [])

    def migrations_that_log() -> None:
        structlog.get_logger("purser.test.cli").info("a structlog line")
        logging.getLogger("purser.test.cli.stdlib").warning("a stdlib line")

    monkeypatch.setattr(cli, "_run_migrations_checked", migrations_that_log)
    path = dataset.build_store(tmp_path / "data")
    try:
        result = CliRunner().invoke(cli.app, ["import-quicken", str(path), "--json"])
    finally:
        configure_logging("INFO")
    assert result.exit_code == 0, (result.output, result.exception)
    assert "accounts" in json.loads(result.stdout)
    assert "a structlog line" in result.stderr
    assert "a stdlib line" in result.stderr


class _Configured(Exception):
    pass


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every command checks the key before it starts. Set it here, not by
    whichever test first starts the database in this process (#1439)."""
    monkeypatch.setenv("PURSER_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("command", "to_stderr"),
    [
        (["serve"], False),
        (["worker"], False),
        (["migrate"], True),
        (["import-quicken", "data"], True),
        (["admin", "purge-retired-rows"], True),
    ],
)
def test_only_serve_and_worker_log_to_stdout(
    command: list[str], to_stderr: bool, encryption_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser import cli

    calls: list[bool] = []

    def record(_level: str, *, stderr: bool = False) -> None:
        calls.append(stderr)
        raise _Configured

    monkeypatch.setattr(cli, "configure_logging", record)
    result = CliRunner().invoke(cli.app, command)
    assert isinstance(result.exception, _Configured), (result.output, result.exception)
    assert calls == [to_stderr]


def test_lines_go_to_the_stream_of_the_moment_chosen_at_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each stream is read when the line is written, so a runner's swapped
    stdout or stderr gets it, and a reconfiguration reaches loggers already
    cached."""
    log = structlog.get_logger("purser.test.stream.choice")
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    try:
        configure_logging("INFO", stderr=True)
        log.info("to stderr")
        configure_logging("INFO")
        log.info("to stdout")
    finally:
        configure_logging("INFO")
    assert "to stderr" in err.getvalue() and "to stderr" not in out.getvalue()
    assert "to stdout" in out.getvalue() and "to stdout" not in err.getvalue()
