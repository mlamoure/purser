"""Agent skills served by the MCP server (issue #723, decision 152).

A skill is an instruction document for the agent's model: Purser serves the
text and runs nothing for it. The sources are ``purser/skills/<name>/SKILL.md``
(Agent Skills format), shipped inside the image, and served three ways:

- the MCP Skills extension (``io.modelcontextprotocol/skills``, SEP-2640):
  ``skills/list`` and ``skills/get`` on modern connections, the files through
  ``resources/read`` at ``skill://<name>/SKILL.md``. FastMCP's
  ``SkillCatalogProvider`` implements it and registers the extension;
- ``read_skill(name)`` below, for clients and gateways that forward tools but
  not the extension (the ``read_series`` precedent, decision 77);
- ``describe``'s ``skills`` list (name and description), so an agent that never
  sees ``skills/list`` still knows what exists.

The installable ``skills/purser/`` folder is generated from the same sources by
``scripts/export_skills.py``. Everything under /mcp passes the same Bearer
wrapper, so the skill resources are read by authenticated callers only; their
text is static and carries no account data.
"""

from pathlib import Path
from typing import Any

from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.types import CallToolResult, TextContent

from purser.mcp._registry import audited_tool, mcp
from purser.privacy import NOTHING

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


def _load() -> dict[str, Skill]:
    """Every folder with a SKILL.md, read once at import. ``from_directory``
    refuses a folder that is not a valid Agent Skill (name rules, a name that
    differs from its folder, symlinks), so a broken skill stops the server
    from starting instead of going missing."""
    folders = sorted(p for p in SKILLS_DIR.iterdir() if (p / "SKILL.md").is_file())
    skills = {folder.name: Skill.from_directory(folder) for folder in folders}
    if not skills:
        raise RuntimeError(f"no agent skills found in {SKILLS_DIR}")
    return skills


SKILLS = _load()
mcp.add_provider(SkillCatalogProvider(SKILLS))


def skill_uri(name: str) -> str:
    return f"skill://{name}/SKILL.md"


def skill_index() -> list[dict[str, Any]]:
    """Name and one-line description of each served skill, by name: what
    ``describe`` and ``GET /llms.txt`` list."""
    return [
        {"name": name, "description": " ".join(skill.description.split())}
        for name, skill in sorted(SKILLS.items())
    ]


@audited_tool(kind="read", entity="skill", scope="read", emits=NOTHING)
async def read_skill(name: str) -> CallToolResult:
    """Read one of Purser's agent skills: step-by-step instructions for a
    job (a weekly review, budgets, bills and card statements, brokerage
    holdings, hand-valued assets, splits and paychecks), to follow with
    Purser's tools. describe lists the skills with a description of when
    each applies; load one only when the task needs it. Returns its
    SKILL.md byte for byte (YAML frontmatter, then Markdown), exactly what
    resources/read serves at skill://<name>/SKILL.md for clients that
    support the MCP Skills extension. Static text: it carries no account
    data."""
    if name not in SKILLS:
        raise ValueError(f"unknown skill {name!r}; Purser serves: {', '.join(sorted(SKILLS))}")
    # FastMCP's own read path, so the text cannot drift from resources/read.
    result = await mcp.read_resource(skill_uri(name))
    body = result.contents[0].content if result.contents else ""
    if not isinstance(body, str):
        raise ValueError(f"{skill_uri(name)} is not text")
    return CallToolResult(content=[TextContent(type="text", text=body)])
