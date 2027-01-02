"""The agent skills (issue #723, decision 152), with no database.

- Every served skill and the installable one are valid Agent Skills
  (https://agentskills.io/specification), the rules the reference validator
  `skills-ref` applies.
- The tool-reference check: every tool call a skill writes (`name(...)` in an
  inline code span) names a registered MCP tool, and every argument it names
  is one that tool takes. A renamed tool or argument fails here instead of
  reaching an agent as an instruction it cannot follow.
- The installable `skills/purser/` folder is what `scripts/export_skills.py`
  generates from the served sources (the CI docs job runs the same check).
- The skills ship: they sit inside the package the image copies.
"""

import asyncio
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SERVED = REPO / "purser" / "skills"
INSTALLABLE = REPO / "skills" / "purser"

sys.path.insert(0, str(REPO / "scripts"))
import export_skills  # noqa: E402

SERVED_NAMES = sorted(p.name for p in SERVED.iterdir() if (p / "SKILL.md").is_file())

# Agent Skills specification: the frontmatter fields it defines, and nothing else.
ALLOWED_FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME = re.compile(r"^(?!-)(?!.*--)[a-z0-9-]{1,64}(?<!-)$")


def _frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, f"{path} must begin with YAML frontmatter"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict), f"{path}: frontmatter must be a mapping"
    return data, text[match.end() :]


def test_built_in_skills_are_served() -> None:
    assert {
        "bills-and-card-statements",
        "brokerage-holdings",
        "budgets",
        "hand-valued-assets",
        "orders-and-receipts",
        "purser-ui",
        "splits-and-paychecks",
        "watch-for-events",
        "weekly-review",
    }.issubset(SERVED_NAMES)


@pytest.mark.parametrize("folder", [*(SERVED / n for n in SERVED_NAMES), INSTALLABLE])
def test_skill_follows_the_agent_skills_specification(folder: Path) -> None:
    data, body = _frontmatter(folder / "SKILL.md")
    assert set(data) <= ALLOWED_FIELDS, f"fields outside the spec: {set(data) - ALLOWED_FIELDS}"
    assert NAME.match(data["name"]) and data["name"] == folder.name
    description = data["description"]
    assert isinstance(description, str) and 0 < len(description.strip()) <= 1024
    if "compatibility" in data:
        assert 1 <= len(data["compatibility"]) <= 500
    metadata = data.get("metadata", {})
    assert isinstance(metadata, dict)
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())
    # Progressive disclosure: the spec asks for a SKILL.md under 500 lines.
    assert len(body.splitlines()) < 500
    # A description says when to use the skill: that is how a client picks it.
    assert "Use when" in description


def test_served_skills_load_the_way_the_server_loads_them() -> None:
    """FastMCP's own validation (the server refuses to start otherwise)."""
    from purser.mcp.tools_skills import SKILLS

    assert sorted(SKILLS) == SERVED_NAMES
    for name, skill in SKILLS.items():
        assert list(skill.files) == ["SKILL.md"], f"{name}: one file per skill"
        assert skill.to_mcp_skill().uri == f"skill://{name}/SKILL.md"


# --------------------------------------------------------------------------
# Tool references
# --------------------------------------------------------------------------

_FENCE = re.compile(r"^```.*?^```", re.DOTALL | re.MULTILINE)
_SPAN = re.compile(r"`([^`]+)`")
_CALL = re.compile(r"\b([a-z][a-z0-9_]*)\(")
_KWARG = re.compile(r"^([a-z_][a-z0-9_]*)\s*=")
_BARE = re.compile(r"^([a-z_][a-z0-9_]*)\??$")


def _split_top_level(args: str) -> list[str]:
    parts, depth, quote, current = [], 0, "", ""
    for ch in args:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += ch
    parts.append(current)
    return [p.strip() for p in parts if p.strip()]


def tool_calls(text: str) -> list[tuple[str, list[str]]]:
    """Every `name(arg, key=value, ...)` written in an inline code span, as
    (name, argument names). Fenced blocks are shell or JSON, not tool calls.
    A value such as `<the asset>`, `...` or a quoted string names nothing."""
    calls = []
    for span in _SPAN.findall(_FENCE.sub("", text)):
        span = " ".join(span.split())
        for match in _CALL.finditer(span):
            depth, end = 0, None
            for i in range(match.end() - 1, len(span)):
                depth += {"(": 1, ")": -1}.get(span[i], 0)
                if depth == 0:
                    end = i
                    break
            assert end is not None, f"unbalanced call in `{span}`"
            names = []
            for part in _split_top_level(span[match.end() : end]):
                found = _KWARG.match(part) or _BARE.match(part)
                if found:
                    names.append(found.group(1))
            calls.append((match.group(1), names))
    return calls


def _tool_params() -> dict[str, set[str]]:
    from purser.mcp.server import mcp

    tools = asyncio.run(mcp.list_tools())
    return {t.name: set(t.parameters.get("properties", {})) for t in tools}


def test_the_reference_parser_reads_calls_and_their_arguments() -> None:
    text = (
        'Call `update_account(account=<the asset>, asset_kind="car")` and\n'
        "`record_sale(account, symbol,\n  lots=[{lot: <ref>, quantity}], dry_run=true)`;\n"
        "`list_holdings` is a bare name.\n```bash\ncurl -fsSL x(y)\n```\n"
    )
    assert tool_calls(text) == [
        ("update_account", ["account", "asset_kind"]),
        ("record_sale", ["account", "symbol", "lots", "dry_run"]),
    ]


SKILL_TEXTS = [
    *(SERVED / n / "SKILL.md" for n in SERVED_NAMES),
    REPO / "scripts" / "purser-skill.template.md",
]


@pytest.mark.parametrize("path", SKILL_TEXTS, ids=lambda p: str(p.relative_to(REPO)))
def test_every_tool_call_a_skill_writes_exists(path: Path) -> None:
    params = _tool_params()
    calls = tool_calls(path.read_text(encoding="utf-8"))
    assert calls or path.name != "SKILL.md", f"{path}: names no tool call"
    problems = []
    for name, args in calls:
        if name not in params:
            problems.append(f"{name}: no such MCP tool")
            continue
        problems.extend(
            f"{name}: takes no argument {arg!r}" for arg in args if arg not in params[name]
        )
    assert not problems, f"{path.relative_to(REPO)}:\n" + "\n".join(sorted(set(problems)))


# --------------------------------------------------------------------------
# One source, two outputs
# --------------------------------------------------------------------------


def test_installable_skill_is_generated_from_the_served_sources() -> None:
    expected = export_skills.render(export_skills.served_skills())
    on_disk = {p.name: p.read_text(encoding="utf-8") for p in INSTALLABLE.glob("*.md")}
    assert on_disk == expected, (
        "skills/purser/ is out of date: run `uv run python scripts/export_skills.py` and commit"
    )


def test_installable_skill_lists_every_served_skill() -> None:
    _, body = _frontmatter(INSTALLABLE / "SKILL.md")
    for name in SERVED_NAMES:
        assert f"[{name}]({name}.md)" in body
        topic = (INSTALLABLE / f"{name}.md").read_text(encoding="utf-8")
        assert topic.startswith(export_skills.MARKER)
        assert _frontmatter(SERVED / name / "SKILL.md")[1].strip() in topic


# --------------------------------------------------------------------------
# The skills ship in the image
# --------------------------------------------------------------------------


def test_skills_are_inside_the_package_the_image_copies() -> None:
    """The image's final stage copies purser/ whole, and .dockerignore leaves
    purser/skills/ in the build context, so the served files are there."""
    from purser.mcp.tools_skills import SKILLS_DIR

    assert SKILLS_DIR == SERVED and SKILLS_DIR.is_relative_to(REPO / "purser")
    final_stage = (REPO / "Dockerfile").read_text().rsplit("\nFROM ", 1)[1]
    assert "\nCOPY purser/ purser/\n" in final_stage
    ignored = (REPO / ".dockerignore").read_text().split()
    assert not any(p.strip("/") in {"purser", "purser/skills", "*.md"} for p in ignored)


def test_each_served_skill_has_a_guide_linked_from_the_overview() -> None:
    docs = REPO / "docs/src/content/docs"
    overview = (docs / "how-to/agent-skills.md").read_text(encoding="utf-8")
    for name in SERVED_NAMES:
        assert (docs / "skills" / f"{name}.md").is_file()
        assert f"](../../skills/{name}/)" in overview
