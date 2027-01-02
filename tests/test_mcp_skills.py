"""Skills over MCP on a running server (issue #723, decision 152).

A client on the 2026-07-28 protocol that opts into the Skills extension
lists and gets the skills and reads their files through resources/read, with
digests and sizes that match the bytes; a client that forwards tools only
gets the same text from read_skill, and describe lists the skills."""

import asyncio
import hashlib
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from purser.mcp.tools_skills import SKILLS
from tests.test_mcp import LiveServer, _mcp_call, _mcp_raw


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def tokens(admin_client: TestClient) -> dict[str, str]:
    out = {}
    for name, scopes in [("reader", ["read"]), ("writer", ["write"])]:
        out[name] = admin_client.post("/tokens", json={"name": name, "scopes": scopes}).json()[
            "token"
        ]
    return out


def _skills_session(url: str, token: str, *, opt_in: bool = True) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        from fastmcp import Client
        from fastmcp.skills import SkillsClientExtension

        extensions = [SkillsClientExtension()] if opt_in else []
        async with Client(f"{url}/mcp", auth=token, extensions=extensions) as client:
            out: dict[str, Any] = {
                "protocol": client.protocol_version,
                "extensions": dict(client.server_capabilities.extensions or {}),
            }
            if not opt_in:
                return out
            listed = await client.list_skills()
            out["listed"] = {s.frontmatter.name: s for s in listed}
            out["got"] = await client.get_skill_mcp("skill://budgets/SKILL.md")
            out["files"] = {}
            for skill in listed:
                for resource in skill.resources:  # type: ignore[union-attr]
                    contents = await client.read_resource(resource.uri)
                    out["files"][resource.uri] = (resource, contents[0].text)  # type: ignore[union-attr]
            # FastMCP's own loader: verifies every digest, size and the frontmatter.
            out["loaded"] = await client.read_skill("skill://weekly-review/SKILL.md")
            try:
                await client.get_skill_mcp("skill://no-such-skill/SKILL.md")
            except Exception as exc:
                out["unknown"] = str(exc)
            return out

    return asyncio.run(run())


class TestSkillsExtension:
    def test_list_get_and_read_on_the_current_protocol(
        self, tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        out = _skills_session(live_server.url, tokens["reader"])
        assert out["protocol"] == "2026-07-28"
        assert "io.modelcontextprotocol/skills" in out["extensions"]
        assert sorted(out["listed"]) == sorted(SKILLS)
        for name, entry in out["listed"].items():
            assert entry.uri == f"skill://{name}/SKILL.md"
            assert entry.frontmatter.root == SKILLS[name].frontmatter.root
        assert out["got"].skill.frontmatter.name == "budgets"
        for uri, (resource, text) in out["files"].items():
            data = text.encode("utf-8")
            assert resource.size == len(data), uri
            assert resource.digest == f"sha256:{hashlib.sha256(data).hexdigest()}", uri
            name = uri.removeprefix("skill://").split("/")[0]
            assert data == SKILLS[name].files["SKILL.md"]
        assert out["loaded"].name == "weekly-review"
        assert "Unknown skill URI" in out["unknown"]

    def test_a_client_that_does_not_opt_in_still_connects(
        self, tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        out = _skills_session(live_server.url, tokens["reader"], opt_in=False)
        assert "io.modelcontextprotocol/skills" in out["extensions"]


class TestReadSkillTool:
    @pytest.mark.parametrize("name", ["budgets", "orders-and-receipts"])
    def test_read_skill_returns_the_served_file_byte_for_byte(
        self, tokens: dict[str, str], live_server: LiveServer, name: str
    ) -> None:
        result = _mcp_raw(live_server.url, tokens["reader"], "read_skill", {"name": name})
        assert not result.is_error
        assert result.structured_content is None
        assert result.content[0].text.encode() == SKILLS[name].files["SKILL.md"]

    def test_an_unknown_skill_names_the_served_ones(
        self, tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        result = _mcp_raw(live_server.url, tokens["reader"], "read_skill", {"name": "taxes"})
        assert result.is_error
        assert "unknown skill 'taxes'" in result.content[0].text
        assert "weekly-review" in result.content[0].text

    def test_read_skill_needs_read_scope(
        self, tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        result = _mcp_raw(live_server.url, tokens["writer"], "read_skill", {"name": "budgets"})
        assert result.is_error
        assert "requires scope: read" in result.content[0].text

    def test_describe_lists_the_skills(
        self, tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        (described,) = _mcp_call(live_server.url, tokens["reader"], [("describe", {})])
        # Discovery carries only metadata, regardless of how many skills ship.
        assert described["skills"] == [
            {"name": name, "description": " ".join(skill.description.split())}
            for name, skill in sorted(SKILLS.items())
        ]
        assert all("Use when" in item["description"] for item in described["skills"])
        assert "read_skill" in described["conventions"]["skills"]
        assert "trigger_sync" in described["conventions"]["sync"]


def test_llms_txt_lists_the_skills(client: TestClient, clean_db: None) -> None:
    text = client.get("/llms.txt").text
    assert "## Skills" in text
    for name in SKILLS:
        assert f"- **{name}**:" in text
