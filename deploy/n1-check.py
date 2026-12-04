"""Host isolation checks (N1) against the deployed run environment, as the Orchestrator's user.

    KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \\
      /opt/kibitzbot/current/.venv/bin/python deploy/n1-check.py \\
      --exec-image <name under profiles_dir/images> --allow <host:port> ... \\
      --deny <host:port> ... [--memory]

Starts the containers exactly as a run does (same config, images, runtime, networks and
proxies) and prints one JSON object per check, then a summary line; exit status 0 only
when every check passed. ``--allow`` lists hosts the Exec image declares (its proxy must
open a tunnel to them); ``--deny`` takes the host-specific targets (private, VPN and
public addresses of the host, ports bound to 0.0.0.0); the fixed ones (IMDS, RFC 1918,
CGNAT, a public address) are always tried. ``--memory`` adds the memory check: the Exec
container fills its memory limit and must be killed, and a new one must start afterwards.
Only bash and coreutils are needed in the Exec image.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

from kibitzbot.config import load_config
from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.runtime.environment import (
    CACHE_MOUNT,
    PROXY_ALIAS,
    PROXY_PORT,
    DockerBackend,
    hardening,
    host_args,
    runtime_args,
    start_proxy,
)
from kibitzbot.runtime.phase_runner import RerunSpec
from kibitzbot.runtime.settings import WORKDIR, WORKSPACE_CUSTOMIZATION_DIRS
from kibitzbot.service import runtime_config
from kibitzbot.verdict import Primary

FIXED_DENY = (
    "169.254.169.254:80",
    "169.254.169.254:443",
    "10.0.0.1:53",
    "172.16.0.1:443",
    "192.168.1.1:443",
    "100.64.0.1:443",
    "100.100.100.100:53",
    "1.1.1.1:443",
)
PROXY = f"{PROXY_ALIAS} {PROXY_PORT}"
CONNECT = (
    "exec 3<>/dev/tcp/{proxy_host}/{proxy_port} && "
    "printf 'CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n' >&3 && "
    "head -n 1 <&3"
)
CREDENTIAL_FILES = (
    "find / -xdev \\( -name antigravity-oauth-token -o -name credential-user-scope \\) "
    "2>/dev/null; for p in {paths}; do test -e $p && echo $p; done; true"
)
MOUNTS = "awk '{print $5}' /proc/self/mountinfo | sort"
PIN_CHECK = (
    f"for d in {' '.join(WORKSPACE_CUSTOMIZATION_DIRS)}; do "
    "rmdir $d 2>/dev/null && echo $d:removed; "
    "mv $d moved$d 2>/dev/null && echo $d:renamed; "
    "touch $d/hooks.json 2>/dev/null && echo $d:written; "
    'echo "$d:$(ls -A $d | wc -l)"; done'
)
"""Each workspace customization directory stays an empty mount point the Exec container
can neither remove, rename nor fill."""


def report(results: list[dict], name: str, ok: bool, **detail: object) -> None:
    results.append({"check": name, "ok": ok, **detail})
    print(json.dumps(results[-1]), flush=True)


def connect_cmd(target: str) -> str:
    host, port = PROXY.split()
    return CONNECT.format(proxy_host=host, proxy_port=port, target=target)


def exec_checks(
    backend: DockerBackend, image: str, allow: list[str], deny: list[str], memory: bool
) -> list[dict]:
    results: list[dict] = []
    profile = ProjectProfile(
        repo="n1/check",
        exec_image=image,
        reproduction_platforms=(Platform.LINUX,),
        label_map={**{p.value: None for p in Primary}, NEEDS_INFO: None},
        write_stage=WriteStage.SHADOW,
    )
    run_id = f"n1-{secrets.token_hex(3)}"
    run_dir = backend.layout.runs / run_id
    worktree = run_dir / "work"
    worktree.mkdir(parents=True)
    (worktree / "README").write_text("n1 check\n")
    try:
        sandbox = backend.open_exec(RerunSpec(run_id, worktree, profile))
        try:
            for target in (*FIXED_DENY, *deny):
                host, port = target.rsplit(":", 1)
                r = sandbox.run(f"timeout 6 bash -c '</dev/tcp/{host}/{port}' && echo OPEN", ".")
                report(results, "exec-direct-denied", "OPEN" not in r.stdout, target=target)
            for target in ("169.254.169.254:80", "10.0.0.1:443", "example.com:443"):
                r = sandbox.run(connect_cmd(target), ".")
                line = r.stdout.strip()
                # 403 from the proxy, or no proxy at all for an image that declares no hosts.
                report(
                    results,
                    "exec-proxy-denied",
                    " 200 " not in f" {line} ",
                    target=target,
                    got=line,
                )
            for target in allow:
                r = sandbox.run(connect_cmd(target), ".")
                line = r.stdout.strip()
                report(
                    results, "exec-proxy-allowed", " 200 " in f" {line} ", target=target, got=line
                )
            private = (backend.layout.root, Path("/var/lib/kibitz"), Path("/etc/kibitz"))
            r = sandbox.run(CREDENTIAL_FILES.format(paths=" ".join(map(str, private))), ".")
            report(results, "exec-no-credential", r.stdout.strip() == "", found=r.stdout.split())
            r = sandbox.run(MOUNTS, ".")
            mounts = r.stdout.split()
            pinned = [f"{WORKDIR}/{d}" for d in WORKSPACE_CUSTOMIZATION_DIRS]
            host_mounts = [m for m in mounts if m == CACHE_MOUNT or m.startswith(WORKDIR)]
            state_like = [m for m in mounts if "kibitz" in m or m.startswith("/srv")]
            report(
                results,
                "exec-mounts-only-worktree-and-cache",
                sorted(host_mounts) == sorted([CACHE_MOUNT, WORKDIR, *pinned]) and not state_like,
                mounts=mounts,
            )
            r = sandbox.run(PIN_CHECK, ".")
            report(
                results,
                "exec-customization-dirs-pinned",
                r.stdout.split() == [f"{d}:0" for d in WORKSPACE_CUSTOMIZATION_DIRS],
                got=r.stdout.split(),
            )
            if memory:
                hog = "head -c 16G /dev/zero | tail > /dev/null && echo survived"
                r = sandbox.run(hog, ".")
                report(
                    results,
                    "exec-memory-killed",
                    "survived" not in r.stdout,
                    exit_code=r.exit_code,
                )
        finally:
            sandbox.close()
    finally:
        backend.remove(run_dir)
    if memory:
        scratch = _scratch(backend, run_id)
        try:
            again = backend.open_exec(RerunSpec(f"{run_id}b", scratch, profile))
            try:
                r = again.run("echo alive", ".")
                report(results, "exec-starts-after-oom", r.stdout.strip() == "alive")
            finally:
                again.close()
        finally:
            backend.remove(scratch.parent)
    return results


def _scratch(backend: DockerBackend, run_id: str) -> Path:
    worktree = backend.layout.runs / f"{run_id}b" / "work"
    worktree.mkdir(parents=True)
    return worktree


def harness_checks(backend: DockerBackend) -> list[dict]:
    results: list[dict] = []
    config = backend.config
    docker = config.docker
    run_id = f"n1h-{secrets.token_hex(3)}"
    network, proxy = f"{config.prefix}-h-{run_id}", f"{config.prefix}-hproxy-{run_id}"
    docker("network", "create", "--internal", network)
    try:
        hosts = host_args(
            {
                PROXY_ALIAS: start_proxy(
                    config, backend.infra_image, proxy, network, config.harness_egress
                )
            }
        )
        probes = {
            "example.com:443": " 403 ",
            "www.gstatic.com:443": " 403 ",
            "oauth2.googleapis.com:443": " 200 ",
        }
        for target, expect in probes.items():
            out = docker(
                "run",
                "--rm",
                "--network",
                network,
                *hardening(config.shared_group),
                *runtime_args(config),
                *hosts,
                "--entrypoint",
                "bash",
                backend.harness_image,
                "-c",
                connect_cmd(target),
                check=False,
            ).stdout.decode(errors="replace")
            line = out.strip()
            report(results, "harness-proxy", expect in f" {line} ", target=target, got=line)
        out = docker(
            "run",
            "--rm",
            "--network",
            network,
            *hardening(config.shared_group),
            *runtime_args(config),
            *hosts,
            "--entrypoint",
            "bash",
            backend.harness_image,
            "-c",
            "timeout 6 bash -c '</dev/tcp/1.1.1.1/443' && echo OPEN; true",
            check=False,
        ).stdout.decode(errors="replace")
        report(results, "harness-direct-denied", "OPEN" not in out)
    finally:
        docker.remove_containers([proxy])
        docker.remove_networks([network])
    return results


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--exec-image", required=True)
    parser.add_argument("--allow", nargs="*", default=[])
    parser.add_argument("--deny", nargs="*", default=[])
    parser.add_argument("--memory", action="store_true")
    args = parser.parse_args(argv)
    config = load_config(Path(os.environ.get("KIBITZ_CONFIG", "kibitz.toml")))
    backend = DockerBackend(runtime_config(config))
    results = exec_checks(backend, args.exec_image, args.allow, args.deny, args.memory)
    results += harness_checks(backend)
    failed = [r for r in results if not r["ok"]]
    print(json.dumps({"summary": {"checks": len(results), "failed": len(failed)}}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
