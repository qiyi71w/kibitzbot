"""Generated agy configuration of a run's HOME."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kibitzbot.runtime import settings


def _home(web_search: bool = False) -> dict[str, tuple[bytes, int]]:
    return settings.home_files(
        mcp_url="http://kibitz-mcp:8080/mcp/run1",
        mcp_token="token-1",  # noqa: S106 - synthetic
        mcp_tools=["exec_command", "search_issues"],
        agent="kibitz-run1",
        web_search=web_search,
    )


def _frontmatter_tools(text: str) -> list[str]:
    head = text.split("---")[1]
    lines = head.splitlines()
    start = lines.index("tools:") + 1
    return [line.strip()[2:] for line in lines[start:] if line.startswith("  - ")]


def test_settings_deny_commands_url_tools_and_credential_dirs_and_allow_workspace_and_mcp() -> None:
    data = json.loads(_home()[settings.SETTINGS_FILE][0])

    assert data["agentMode"] == ""
    assert data["toolPermission"] == "request-review"
    assert data["enableTerminalSandbox"] is False
    assert set(data["permissions"]["deny"]) == {
        "command(*)",
        "read_url(*)",
        "execute_url(*)",
        "download_url(*)",
        "read_file(/home/agy/.gemini)",
        "read_file(/home/agy/.config/antigravity)",
    }
    assert set(data["permissions"]["allow"]) == {
        "read_file(/work)",
        "write_file(/work)",
        "mcp(kibitz/*)",
    }


def test_home_carries_only_generated_files_and_no_shared_config() -> None:
    files = _home()

    assert set(files) == {
        settings.SETTINGS_FILE,
        settings.MCP_CONFIG_FILE,
        f"{settings.AGENTS_DIR}/kibitz-run1.md",
    }
    assert ".gemini/config/config.json" not in files
    assert "mcpServers" not in json.loads(files[settings.SETTINGS_FILE][0])


def test_mcp_config_points_at_the_run_endpoint_with_its_token_and_eager_tools() -> None:
    content, mode = _home()[settings.MCP_CONFIG_FILE]
    server = json.loads(content)["mcpServers"]["kibitz"]

    assert server["serverUrl"] == "http://kibitz-mcp:8080/mcp/run1"
    assert server["headers"] == {"Authorization": "Bearer token-1"}
    assert server["tools"] == {"exec_command": {"eager": True}, "search_issues": {"eager": True}}
    assert mode == 0o600


@pytest.mark.parametrize(
    ("web_search", "tools"),
    [
        (False, ["finish", "read_file", "write_file", "edit_file"]),
        (True, ["finish", "read_file", "write_file", "edit_file", "search_web"]),
    ],
)
def test_main_agent_whitelists_the_run_tool_set(web_search: bool, tools: list[str]) -> None:
    text = _home(web_search)[f"{settings.AGENTS_DIR}/kibitz-run1.md"][0].decode()

    assert _frontmatter_tools(text) == tools
    assert "name: kibitz-run1\n" in text
    assert "inheritMcp: true\n" in text
    assert "mainAgent: true\n" in text
    assert "subagent: false\n" in text
    assert "invoke_subagent" not in text
    assert "run_command" not in text


def test_agent_name_avoids_agents_the_repository_defines(tmp_path: Path) -> None:
    agents = tmp_path / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / "kibitz-r1.md").write_text("---\nname: helper\n---\n")
    (agents / "other.md").write_text("---\nname: kibitz-r1-1\n---\n")

    taken = settings.repository_agent_names(tmp_path)

    assert taken == {"kibitz-r1", "helper", "other", "kibitz-r1-1"}
    assert settings.agent_name("r1", taken) == "kibitz-r1-2"
    assert settings.agent_name("r2", taken) == "kibitz-r2"
