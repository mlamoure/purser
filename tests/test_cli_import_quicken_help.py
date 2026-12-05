"""``purser import-quicken --help`` and the CLI reference name the same
request keys and options (#1000 item 3), both taken from the request model,
so neither can fall behind the other again."""

import re
from pathlib import Path
from typing import Any

import typer.main
from typer.testing import CliRunner

from purser.api.quicken import QuickenImportRequest
from purser.api.quicken_investment_models import InvestmentOptions
from purser.cli import app

REFERENCE = Path(__file__).parent.parent / "docs/src/content/docs/reference/cli.md"

# Notes a starting request leaves for the person; the import ignores them.
NOT_AN_OPTION = {"review"}


def _command() -> Any:
    return typer.main.get_command(app).commands["import-quicken"]  # type: ignore[attr-defined]


def _param(name: str) -> Any:
    return next(p for p in _command().params if p.name == name)


def _request_keys() -> set[str]:
    return (set(QuickenImportRequest.model_fields) - NOT_AN_OPTION) | set(
        InvestmentOptions.model_fields
    )


def _reference_section() -> str:
    text = REFERENCE.read_text()
    # Up to the next command or section heading: other commands follow it.
    return re.split(r"\n##+ ", text.split("### purser import-quicken", 1)[1], maxsplit=1)[0]


def test_the_help_names_every_request_key() -> None:
    help_text = _param("request").help or ""
    named = set(re.findall(r"[a-z]+(?:_[a-z]+)+|\b[a-z]+\b", help_text))
    assert _request_keys() <= named, _request_keys() - named


def test_the_reference_names_every_request_key() -> None:
    bullet = _reference_section().split("- `--request FILE`", 1)[1].split("\n- ", 1)[0]
    named = set(re.findall(r"`([a-z_]+)`", bullet))
    assert _request_keys() <= named, _request_keys() - named


def test_the_help_and_the_reference_name_the_same_options() -> None:
    options = {o for p in _command().params for o in getattr(p, "opts", []) if o.startswith("--")}
    in_reference = set(re.findall(r"`(--[a-z-]+)", _reference_section()))
    assert options == in_reference


def test_the_help_says_what_the_reference_says_about_a_run() -> None:
    # The command's own text, not the rendered --help: rich colours and wraps
    # that differently on a CI runner.
    text = " ".join((_command().help or "").split())
    for said in ("warning:", "error:", "investment", "--apply needs --request"):
        assert said in text, said
    assert "Needs --request" in (_param("apply").help or "")
    assert CliRunner().invoke(app, ["import-quicken", "--help"]).exit_code == 0
