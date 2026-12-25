"""SCHEMA.md is what scripts/export_schema.py writes for the migrated schema (#1593)."""

import difflib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import Engine, text

ROOT = Path(__file__).resolve().parent.parent
REFERENCE = ROOT / "SCHEMA.md"
REGENERATE = "uv run python scripts/export_schema.py > SCHEMA.md"
DIFF_LINES = 40


@pytest.fixture(scope="module")
def exporter() -> ModuleType:
    path = ROOT / "scripts" / "export_schema.py"
    spec = importlib.util.spec_from_file_location("export_schema", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_reference_matches_the_migrations(
    exporter: ModuleType, migrated_engine: Engine
) -> None:
    with migrated_engine.connect() as connection:
        rendered = exporter.render_schema(connection)
    committed = REFERENCE.read_text(encoding="utf-8") if REFERENCE.exists() else ""
    if rendered == committed:
        return
    diff = list(
        difflib.unified_diff(
            committed.splitlines(),
            rendered.splitlines(),
            "SCHEMA.md",
            "the migrated database",
            lineterm="",
            n=1,
        )
    )
    more = len(diff) - DIFF_LINES
    shown = diff[:DIFF_LINES] + ([f"... {more} more lines"] if more > 0 else [])
    pytest.fail(
        "SCHEMA.md is not the schema the migrations make. Regenerate and commit it:\n"
        f"  {REGENERATE}\n\n" + "\n".join(shown),
        pytrace=False,
    )


def test_an_object_the_exporter_cannot_describe_is_refused(
    exporter: ModuleType, migrated_engine: Engine
) -> None:
    """A new kind of object fails the gate instead of going unmentioned."""
    with migrated_engine.connect() as connection:
        connection.execute(text("CREATE DOMAIN positive_amount AS NUMERIC CHECK (VALUE > 0)"))
        with pytest.raises(RuntimeError, match="domain or range type positive_amount"):
            exporter.render_schema(connection)
        connection.rollback()


def test_wrapping_leaves_quoted_text_alone(exporter: ModuleType) -> None:
    quoted = "'two  spaces, it''s\nkept'"
    wrapped = exporter.wrap_sql(f"CHECK (a =\n   {quoted} AND " + "b > 0 AND " * 20 + "c)")
    assert wrapped.startswith(f"CHECK (a = {quoted} AND b > 0")
    assert "\n    " in wrapped.replace(quoted, "")
