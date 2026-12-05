"""Docker CLI access for the run environment.

Only the ``docker`` client is used; the Orchestrator never hands the daemon socket to a
container. ``Helper`` runs short-lived root containers without network for the file
operations the Orchestrator's own user cannot do on files owned by the container user
(ownership changes, removal, writing into persistent stores, fingerprints).
"""

from __future__ import annotations

import io
import os
import posixpath
import shlex
import subprocess
import tarfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

CONTAINER_UID = 10001
"""User both containers run as; it owns everything they write."""

MANAGED_LABEL = "org.kibitzbot.managed"
"""Label on every image, container, network and volume kibitzbot creates."""

_CLIENT_ENV = ("PATH", "HOME", "XDG_RUNTIME_DIR", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT")


class DockerError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Docker:
    """The ``docker`` client with an environment limited to what it needs."""

    binary: str = "docker"
    env: Mapping[str, str] | None = None

    def client_env(self) -> dict[str, str]:
        source = os.environ if self.env is None else self.env
        return {k: v for k, v in source.items() if k in _CLIENT_ENV}

    def __call__(
        self,
        *args: str,
        input: bytes | None = None,
        check: bool = True,
        timeout: float | None = 600,
    ) -> subprocess.CompletedProcess[bytes]:
        proc = subprocess.run(  # noqa: S603
            [self.binary, *args],
            input=input,
            capture_output=True,
            env=self.client_env(),
            timeout=timeout,
            check=False,
        )
        if check and proc.returncode != 0:
            raise DockerError(
                f"docker {args[0]} failed ({proc.returncode}): "
                + proc.stderr.decode(errors="replace").strip()[-800:]
            )
        return proc

    def text(self, *args: str) -> str:
        return self(*args).stdout.decode(errors="replace").strip()

    def exists(self, kind: str, name: str) -> bool:
        return self(kind, "inspect", name, check=False).returncode == 0

    def remove_containers(self, names: Iterable[str]) -> None:
        names = list(names)
        if names:
            self("rm", "-f", *names, check=False)

    def remove_networks(self, names: Iterable[str]) -> None:
        for name in names:
            if self.exists("network", name):
                self("network", "rm", name, check=False)

    def ensure_bind_volume(self, name: str, directory: Path) -> None:
        """A named volume whose data lives in ``directory`` (subpath mounts need a volume)."""
        directory.mkdir(parents=True, exist_ok=True)
        device = str(directory.resolve())
        if self.exists("volume", name):
            current = self.text("volume", "inspect", "--format", "{{.Options.device}}", name)
            if current != device:
                raise DockerError(f"volume {name} is bound to {current}, expected {device}")
            return
        self(
            "volume",
            "create",
            "--driver",
            "local",
            "--opt",
            "type=none",
            "--opt",
            "o=bind",
            "--opt",
            f"device={device}",
            "--label",
            f"{MANAGED_LABEL}=true",
            name,
        )

    def images(self, label: str) -> list[tuple[str, str]]:
        """``(repository:tag, id)`` of images carrying ``label``."""
        out = self.text(
            "image",
            "ls",
            "--filter",
            f"label={label}",
            "--format",
            "{{.Repository}}:{{.Tag}} {{.ID}}",
        )
        return [tuple(line.split(" ", 1)) for line in out.splitlines() if line]  # type: ignore[misc]

    def remove_image(self, ref: str) -> bool:
        return self("image", "rm", ref, check=False).returncode == 0

    def prune_dangling(self, label: str) -> None:
        self("image", "prune", "--force", "--filter", f"label={label}", check=False)


@dataclass(frozen=True, slots=True)
class Helper:
    """File operations as root in a throwaway container from ``image`` (no network).

    Root of the daemon's user namespace runs with gid 0, the daemon user's group, so with
    ``shared_group`` it reaches the Orchestrator's group-writable run area like the other
    containers do; it cannot take those files over (their owner is not mapped into the
    namespace), which ``own`` therefore leaves as they are.
    """

    docker: Docker
    image: str
    shared_group: bool = False

    def run(
        self,
        script: str,
        mounts: Sequence[tuple[Path | str, str]],
        *,
        input: bytes | None = None,
    ) -> bytes:
        args = [
            "run",
            "--rm",
            "-i",
            "--user",
            "0",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            *("--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER"),
            "--security-opt",
            "no-new-privileges",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--entrypoint",
            "sh",
        ]
        for source, target in mounts:
            if isinstance(source, Path):
                args += ["--mount", f"type=bind,src={source.resolve()},dst={target}"]
            else:
                args += ["--mount", f"type=volume,src={source},dst={target}"]
        return self.docker(*args, self.image, "-c", script, input=input).stdout

    def own(self, directory: Path, names: Iterable[str]) -> None:
        """Give entries of ``directory`` (recursively) to the container user. With a shared
        group they stay the Orchestrator's, group-writable, and the containers use them
        through the group (see ``RuntimeConfig.shared_group``)."""
        if self.shared_group:
            return
        targets = " ".join(shlex.quote(posixpath.join("/m", n)) for n in names)
        self.run(f"chown -R {CONTAINER_UID}:{CONTAINER_UID} {targets}", [(directory, "/m")])

    def remove(self, path: Path) -> None:
        """Delete ``path`` whatever user owns its contents."""
        if not path.exists():
            return
        self.run(f"rm -rf /m/{shlex.quote(path.name)}", [(path.parent, "/m")])
        if path.exists():
            raise DockerError(f"could not remove {path}")

    def write_files(self, target: Path | str, files: Mapping[str, tuple[bytes, int]]) -> None:
        """Write files owned by the container user into a directory or named volume."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, (data, mode) in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), mode
                info.uid = info.gid = CONTAINER_UID
                tar.addfile(info, io.BytesIO(data))
        dirs = {posixpath.dirname(posixpath.join("/m", n)) for n in files}
        if self.shared_group:
            # The target itself is the Orchestrator's, shared through the group: its owner
            # cannot be changed from the daemon's user namespace, and need not be.
            dirs.discard("/m")
        quoted = " ".join(map(shlex.quote, sorted(dirs)))
        mkdirs = f"install -d -o {CONTAINER_UID} -g {CONTAINER_UID} {quoted} && " if dirs else ""
        script = f"{mkdirs}tar -xpf - -C /m --same-owner"
        self.run(script, [(target, "/m")], input=buffer.getvalue())

    def make_dirs(self, target: Path | str, paths: Iterable[str]) -> None:
        """Create directories owned by the container user inside a directory or volume."""
        quoted = " ".join(shlex.quote(posixpath.join("/m", p)) for p in paths)
        if quoted:
            self.run(f"install -d -o {CONTAINER_UID} -g {CONTAINER_UID} {quoted}", [(target, "/m")])

    def sha256(self, target: Path | str, name: str) -> str | None:
        """Fingerprint of a file the Orchestrator may not read (never its content)."""
        path = shlex.quote(posixpath.join("/m", name))
        out = self.run(f"if [ -f {path} ]; then sha256sum {path}; fi", [(target, "/m")])
        return out.decode().split(" ", 1)[0] or None
