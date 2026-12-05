"""Starts agy in the run's Harness container on behalf of ``AgyHarness``.

``AgyHarness`` runs ``python -m kibitzbot.runtime.launch <spec.json> <agy arguments…>`` as
its agy executable. The launcher maps the ``--log-file`` path from the host log directory
to its mount point in the container, runs ``docker run … <agy arguments>`` and passes the
output through unchanged while keeping a copy of stdout and stderr in the run record.

Spec (JSON): ``docker`` (argv up to and including the image), ``env`` (the docker
client's environment), ``log_dir`` and ``log_mount`` (host directory and its mount point)
and ``tee_dir`` (where the copies go).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, cast


def map_log_file(args: list[str], log_dir: Path, log_mount: str) -> list[str]:
    mapped = list(args)
    for i, arg in enumerate(mapped[:-1]):
        if arg == "--log-file":
            path = Path(mapped[i + 1])
            mapped[i + 1] = f"{log_mount}/{path.relative_to(log_dir).as_posix()}"
    return mapped


def _tee(source: IO[bytes], sink: IO[bytes], copy: Path) -> None:
    with copy.open("ab") as f:
        while chunk := source.read1(65536):  # type: ignore[attr-defined]
            sink.write(chunk)
            sink.flush()
            f.write(chunk)


def main(argv: list[str]) -> int:
    spec = json.loads(Path(argv[0]).read_text())
    args = map_log_file(argv[1:], Path(spec["log_dir"]), spec["log_mount"])
    tee_dir = Path(spec["tee_dir"])
    proc = subprocess.Popen(  # noqa: S603
        [*spec["docker"], *args],
        env=spec["env"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = cast(IO[bytes], proc.stdout), cast(IO[bytes], proc.stderr)
    copies = [
        threading.Thread(target=_tee, args=(stdout, sys.stdout.buffer, tee_dir / "stdout")),
        threading.Thread(target=_tee, args=(stderr, sys.stderr.buffer, tee_dir / "stderr")),
    ]
    for thread in copies:
        thread.start()
    for thread in copies:
        thread.join()
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
