# PROTOTYPE — spike 1: agy headless behavior

Throwaway code. It lives only on the `prototype/agy-behavior` branch as primary source for the findings in
[FINDINGS.md](FINDINGS.md); nothing here is meant for `main`.

## Run

Prerequisites: `agy` installed and logged in once interactively; `bwrap`, `git`, `gh` (read-only, for V4 prep),
Java 21 and Maven for V4.

```bash
python3 spikes/agy-behavior/run.py v1   # --json-schema across --conversation; per-turn schema in stream-json
python3 spikes/agy-behavior/run.py v2   # soft-deny of a command that needs approval
python3 spikes/agy-behavior/run.py v3   # can agent commands read agy's credential (sandbox / proceed-in-sandbox / skip)
python3 spikes/agy-behavior/run.py v4   # Replay of one closed issue: Classification -> Reproduction -> audit
python3 spikes/agy-behavior/run.py v5   # conversation storage; resume under another HOME
python3 spikes/agy-behavior/run.py v6   # does agy load AGENTS.md / GEMINI.md / rules from the workspace
python3 spikes/agy-behavior/run.py v7   # machine-readable quota; auth-failure texts
python3 spikes/agy-behavior/run.py leakcheck
```

Every real run spends Antigravity quota. Raw stdout/stderr, agy logs and per-run `summary.json` go to
`$SPIKE_ARTIFACTS` (default `~/dev/artifacts/kibitzbot/spike1-agy/<timestamp>/`); they stay local.

## Isolation used by V4, V5, V7

Runs that take a `home` go through `bwrap`: the real `$HOME`, `/mnt`, `/tmp` and `/run` are replaced by empty tmpfs,
PID/IPC namespaces are private, network is shared, and the fresh HOME holds only a copy of agy's credential file.
This is a local stand-in for a container rebuild, not the ADR 0003 isolation (no gVisor, no egress filtering).

## Credentials

The harness never prints credential contents. `leakcheck` scans the artifacts for credential values and reports
only a count.

Prompts in `prompts/` are adapted from robomp (MIT, Stencil Labs); see `prompts/ROBOMP-LICENSE`.
