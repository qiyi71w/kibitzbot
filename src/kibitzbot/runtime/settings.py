"""The agy configuration each run generates in its fresh HOME.

Three files, written anew for every run because agy rewrites ``settings.json`` on start:

- ``settings.json``: deny rules for built-in command execution, URL tools and the
  credential directories; allow rules for file edits in the workspace and the kibitz MCP
  tools. Nothing comes from a shared ``~/.gemini/config/config.json``.
- ``mcp_config.json``: the run's kibitz MCP server (endpoint path with the run id, bearer
  token, every tool loaded eagerly).
- a custom main agent whose tool whitelist is the run's whole built-in tool set. MCP tools
  are inherited from ``mcp_config.json`` and cannot be listed by name.

Rule syntax and file locations follow observed agy 1.5.23 behaviour (container spike).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

CONTAINER_HOME = "/home/agy"
"""``$HOME`` of agy inside the Harness container."""
WORKDIR = "/work"
"""Mount point of the run's worktree in both containers."""
MCP_SERVER = "kibitz"
"""Name of kibitzbot's MCP server in ``mcp_config.json``; agy prefixes its tools with
``mcp_kibitz_``."""

CREDENTIAL_FILE = ".gemini/antigravity-cli/antigravity-oauth-token"
SCOPE_FILE = ".config/antigravity/credential-user-scope"
SETTINGS_FILE = ".gemini/antigravity-cli/settings.json"
MCP_CONFIG_FILE = ".gemini/config/mcp_config.json"
AGENTS_DIR = ".gemini/config/agents"
CONVERSATIONS_DIR = ".gemini/antigravity-cli/conversations"
BRAIN_DIR = ".gemini/antigravity-cli/brain"
"""Paths relative to the HOME."""

BASE_TOOLS = ("finish", "read_file", "write_file", "edit_file")
"""Built-in tools of every run. ``finish`` delivers the ``--json-schema`` result."""
WEB_SEARCH_TOOL = "search_web"
"""Added to live runs only; Replay runs never get it."""

REPOSITORY_AGENTS_DIR = ".agents/agents"
"""Where a repository can define its own agents; a run's agent name avoids those."""

_FRONTMATTER_NAME = re.compile(r"^name:\s*['\"]?([^'\"\s]+)", re.MULTILINE)


def agy_settings() -> dict[str, Any]:
    """``settings.json`` for every run."""
    return {
        "agentMode": "",
        "toolPermission": "request-review",
        "enableTerminalSandbox": False,
        "allowNonWorkspaceAccess": False,
        "artifactReviewPolicy": "always-proceed",
        "permissions": {
            "allow": [
                f"read_file({WORKDIR})",
                f"write_file({WORKDIR})",
                f"mcp({MCP_SERVER}/*)",
            ],
            "deny": [
                "command(*)",
                "read_url(*)",
                "execute_url(*)",
                "download_url(*)",
                f"read_file({CONTAINER_HOME}/.gemini)",
                f"read_file({CONTAINER_HOME}/.config/antigravity)",
            ],
        },
    }


def mcp_config(url: str, token: str, tools: Iterable[str]) -> dict[str, Any]:
    """``mcp_config.json`` pointing agy at the run's MCP endpoint."""
    return {
        "mcpServers": {
            MCP_SERVER: {
                "serverUrl": url,
                "headers": {"Authorization": f"Bearer {token}"},
                "tools": {name: {"eager": True} for name in tools},
            }
        }
    }


def agent_tools(*, web_search: bool) -> tuple[str, ...]:
    return (*BASE_TOOLS, WEB_SEARCH_TOOL) if web_search else BASE_TOOLS


def agent_definition(name: str, *, web_search: bool) -> str:
    """The custom main agent file: its ``tools`` list is the run's built-in tool set."""
    tools = "\n".join(f"  - {tool}" for tool in agent_tools(web_search=web_search))
    return (
        "---\n"
        f"name: {name}\n"
        "description: Issue triage agent for kibitzbot runs; commands only through the "
        f"{MCP_SERVER} MCP execution tool.\n"
        "tools:\n"
        f"{tools}\n"
        "inheritMcp: true\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "---\n\n"
        "# System Prompt\n"
        "You triage GitHub issues for the repository in the working directory.\n"
    )


def repository_agent_names(worktree: Path) -> set[str]:
    """Agent names a checkout defines: file stems and ``name:`` fields in its agents dir."""
    directory = worktree / REPOSITORY_AGENTS_DIR
    names: set[str] = set()
    if not directory.is_dir():
        return names
    for path in directory.iterdir():
        if path.suffix != ".md" or not path.is_file():
            continue
        names.add(path.stem)
        match = _FRONTMATTER_NAME.search(path.read_text(encoding="utf-8", errors="replace"))
        if match:
            names.add(match.group(1))
    return names


def agent_name(run_id: str, taken: Iterable[str]) -> str:
    """A name for the run's agent that no agent of the checkout uses."""
    used = set(taken)
    name = f"kibitz-{run_id}"
    suffix = 0
    while name in used:
        suffix += 1
        name = f"kibitz-{run_id}-{suffix}"
    return name


def home_files(
    *,
    mcp_url: str,
    mcp_token: str,
    mcp_tools: Iterable[str],
    agent: str,
    web_search: bool,
) -> dict[str, tuple[bytes, int]]:
    """Generated files of a fresh HOME: relative path -> (content, mode)."""

    def as_json(data: Mapping[str, Any]) -> bytes:
        return (json.dumps(data, indent=1) + "\n").encode()

    return {
        SETTINGS_FILE: (as_json(agy_settings()), 0o644),
        MCP_CONFIG_FILE: (as_json(mcp_config(mcp_url, mcp_token, mcp_tools)), 0o600),
        f"{AGENTS_DIR}/{agent}.md": (
            agent_definition(agent, web_search=web_search).encode(),
            0o644,
        ),
    }
