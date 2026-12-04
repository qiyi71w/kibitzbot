"""Stand-in for agy inside a test Harness image (no model, no Google hosts).

Does what the run environment has to support: reads the generated HOME, completes the
MCP handshake through the relay, runs one command with ``exec_command``, rewrites the
credential file in place (as agy does after a refresh), adds a turn to the conversation
files and prints a stream-json result with a Classification Verdict.

Given the Reproduction schema it first writes a scratch test into the checkout (as the
agent's ``write_file`` does), runs it and claims the failure as reproduced.
"""

import json
import os
import sys
import urllib.request
import uuid
from pathlib import Path

HOME = Path(os.environ["HOME"])
CLI = HOME / ".gemini" / "antigravity-cli"
COMMAND = "cat calc.py && id -u && (test -e /home/agy && echo home-visible || echo no-home)"
REPRO_COMMAND = "python3 test_mean.py"
REPRO_TEST = "import calc\nassert calc.mean([2, 4]) == 3.0, calc.mean([2, 4])\n"
REPRO_EXCERPT = "AssertionError: 6.0"


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def rpc(url, token, method, params, mid):
    body = json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}).encode()
    request = urllib.request.Request(  # noqa: S310 - the run's MCP endpoint, always http
        url,
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read())


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")


def main(args):
    if args[:1] == ["usage"]:
        # Like agy: without a login it asks to sign in; with one it reports the pools.
        if not (CLI / "antigravity-oauth-token").is_file():
            sys.stderr.write(
                "Error: Please sign in to view account usage. "
                "Launch the CLI without arguments to sign in.\n"
            )
            return 1
        bucket = {
            "id": "gemini-5h",
            "remaining_fraction": 0.5,
            "reset_time": "2030-01-01T00:00:00Z",
        }
        emit({"command": {"data": {"groups": [{"buckets": [bucket]}]}}})
        return 0
    log = option(args, "--log-file")
    Path(log).write_text("fake agy log\n")
    agent = option(args, "--agent")
    assert (HOME / ".gemini/config/agents" / f"{agent}.md").is_file(), "agent file missing"
    assert (CLI / "settings.json").is_file(), "settings missing"
    server = json.loads((HOME / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
    url = server["kibitz"]["serverUrl"]
    token = server["kibitz"]["headers"]["Authorization"].removeprefix("Bearer ")

    conversation = option(args, "--conversation")
    if conversation and not (CLI / "conversations" / f"{conversation}.db").exists():
        emit(
            {"status": "ERROR", "conversation_id": conversation, "error": "conversation not found"}
        )
        return 1
    conversation = conversation or str(uuid.uuid4())

    reproduction = "outcome" in json.loads(option(args, "--json-schema"))["properties"]
    command = COMMAND
    if reproduction:
        Path("/work/test_mean.py").write_text(REPRO_TEST)
        command = REPRO_COMMAND

    rpc(url, token, "initialize", {"protocolVersion": "2025-11-25"}, 1)
    result = rpc(
        url, token, "tools/call", {"name": "exec_command", "arguments": {"command": command}}, 2
    )
    output = result["result"]["content"][0]["text"]

    with (CLI / "antigravity-oauth-token").open("r+b") as f:
        f.seek(0)
        f.write(b"refreshed-credential\n")
        f.truncate()
    db = CLI / "conversations" / f"{conversation}.db"
    with db.open("a") as f:
        f.write("turn\n")
    (CLI / "brain" / conversation).mkdir(exist_ok=True)
    turns = len(db.read_text().splitlines())

    emit({"event": "init", "conversation_id": conversation, "init": {}})
    step = {"step_index": 2, "step_type": "tool", "tool_name": "mcp_kibitz_exec_command"}
    info = {"name": "mcp_kibitz_exec_command", "parameters": {"command": command}}
    emit({"event": "step_update", "step_update": {**step, "state": "ACTIVE", "tool_info": info}})
    emit(
        {
            "event": "step_update",
            "step_update": {**step, "state": "DONE", "tool_info": {**info, "output": output}},
        }
    )
    if reproduction:
        exit_code = int(output.split("\n", 1)[0].removeprefix("exit_code: "))
        verdict = {
            "outcome": "reproduced",
            "summary": "mean([2, 4]) returns 6.0.",
            "observed": "6.0",
            "expected": "3.0",
            "commands": [
                {"command": command, "exit_code": exit_code, "output_excerpt": REPRO_EXCERPT}
            ],
            "suspected_location": ["calc.py:2"],
            "unable_reason": "",
            "required_platform": "",
            "static_findings": "",
            "missing_info": [],
            "explanation": "Reproduced.",
        }
    else:
        verdict = {
            "primary": "bug",
            "rationale": "mean() divides by len - 1.",
            "duplicate_of": 0,
            "fixed_in": "",
            "priority": "p2",
            "needs_reproduction": True,
            "reproduction_plan": "Call mean([2, 4]) and compare with 3.0.",
            "reply_language": "en",
            "code_refs": ["calc.py:2"],
            "explanation": "This is a bug.",
            "static_findings": "",
        }
    emit(
        {
            "event": "result",
            "result": {
                "conversation_id": conversation,
                "status": "SUCCESS",
                "structured_output": verdict,
                "usage": {"input_tokens": 5 * turns, "total_tokens": 6 * turns},
                "duration_seconds": 1.0 * turns,
                "num_turns": turns,
            },
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
