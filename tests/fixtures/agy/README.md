# agy recordings for the Harness fake

Each directory is one agy run replayed by `kibitzbot.testing.fake_agy`: `stdout` (stream-json lines, or the plain
JSON envelope agy prints for some failures), `stderr`, an optional `agy.log` fragment and `meta.json`
(`exit_code`, optional `delay_seconds`).

## Conditions

All recordings come from agy 1.5.23 on linux_amd64 (WSL2). Recordings marked *spike* come from the agy behaviour
spike (branch `prototype/agy-behavior`, `spikes/agy-behavior/`), whose runs used a bwrap jail with a fresh HOME for
the login cases and the Replay cases. Recordings marked *real entry* come from `tests/test_real_agy.py` run without
bwrap, with a fresh HOME and the default-mode settings of `AgyHarness`.

## Sanitizing

Removed or replaced before committing: account e-mail and every other log line (only `soft-denying` lines are kept
from agy logs), local paths (replaced by `/workspace`), conversation ids (replaced by fixed synthetic UUIDs), the
tool list in `init` events (shortened), the OAuth login URL (replaced by `<redacted>`), and the output of one probe
command (shortened to its result line). Replay recordings keep only the `init` and `result` events. Raw outputs stay
outside the repository.

## Recordings

| Directory | Source | What it shows |
|---|---|---|
| `classification-success` | real entry | v1 Classification Verdict in `structured_output` on a synthetic repository; some `read_file` steps end in `ERROR` because the file does not exist, which is not a Soft denial |
| `soft-deny-default-mode` | spike V2 | default mode, `run_command` needing approval: stderr `auto-denied`, log `soft-denying`, tool step `DONE` without output |
| `soft-deny-sandbox-escape` | spike V3 | request to run outside the terminal sandbox: stderr `auto-denied`, log `soft-denying`, tool step `ERROR` with `permission check failed` |
| `soft-deny-stderr-only` | composed | `classification-success` plus the V2 stderr |
| `soft-deny-log-only` | composed | `classification-success` plus the V2 log line |
| `soft-deny-tool-error-only` | composed | `classification-success` plus the V3 `ERROR` tool step |
| `soft-deny-command-without-output-only` | composed | `classification-success` plus the V2 `DONE` tool step without output |
| `soft-deny-mcp-exec-without-output-only` | composed | `classification-success` plus an MCP `exec_command` step `DONE` without output (container spike, no MCP allow rule) |
| `soft-deny-subagent-step-only` | composed | `classification-success` plus the start and end of a `step_type=subagent` step (container spike) |
| `search-web-step` | composed | `classification-success` plus a `search_web` step, which ends `DONE` without output (container spike) |
| `auth-required-print` | spike V7 | no credential, `--output-format json`: exit 1, `Error: authentication required. Run 'agy' to log in, then retry.` |
| `auth-required-stream-json` | real entry | no credential, stream-json: exit 1 after a 60 s wait, `Authentication required. Please visit the URL to log in:` |
| `auth-text-in-tool-output` | synthetic | an MCP `exec_command` step whose output contains `Authentication required`, then exit 1 with a non-login `error` in the result: not a login failure |
| `auth-sign-in-usage` | spike V7 | `agy usage --json` without credential: exit 1, `Please sign in to view account usage` |
| `usage-json` | spike V7 | `agy usage --json` with a valid credential |
| `v4-classification` | spike V4 | first phase of a conversation (prototype schema), cumulative usage |
| `v4-reproduction-resumed` | spike V4 | second phase resumed with `--conversation`, cumulative usage |
| `prototype-schema-classification` | spike V4 | Classification recorded with the prototype schema, which lacks fields v1 requires |
| `hangs` | synthetic | a process that produces nothing and does not exit in time |

*Composed* recordings splice one recorded fragment into `classification-success` so each Soft denial signal can be
tested alone. The container spike fragments come from the agy container spike (branch `prototype/agy-container`,
`spikes/agy-container/`: agy 1.5.23 in a container, generated settings, `gemini-4-hydrogen-medium`); their
conversation ids and the subagent log path are replaced by synthetic values.
