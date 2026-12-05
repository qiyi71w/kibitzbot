"""Harness fake: a stand-in ``agy`` process that replays one recorded run.

Used at the process boundary of ``AgyHarness``::

    AgyHarness(agy_command=fake_agy_command(recording_dir), home=..., log_dir=...)

A recording directory holds ``stdout`` (stream-json lines), ``stderr``, an optional
``agy.log`` fragment copied to the ``--log-file`` path agy was given, and ``meta.json``
with ``exit_code`` and an optional ``delay_seconds`` before exiting. With ``record`` the
fake also writes the arguments and environment it received as JSON
(``{"argv": [...], "env": {...}}``).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def fake_agy_command(recording: Path, record: Path | None = None) -> tuple[str, ...]:
    """``agy_command`` for ``AgyHarness`` that replays ``recording``."""
    command = (sys.executable, "-m", "kibitzbot.testing.fake_agy", "--recording", str(recording))
    if record is not None:
        command += ("--record", str(record))
    return command


def _replay(argv: list[str]) -> int:
    options: dict[str, str] = {}
    while argv[:1] and argv[0] in ("--recording", "--record"):
        options[argv[0]] = argv[1]
        argv = argv[2:]
    recording = Path(options["--recording"])
    if "--record" in options:
        Path(options["--record"]).write_text(json.dumps({"argv": argv, "env": dict(os.environ)}))
    meta = json.loads((recording / "meta.json").read_text())
    log = recording / "agy.log"
    if "--log-file" in argv and log.exists():
        Path(argv[argv.index("--log-file") + 1]).write_text(log.read_text())
    sys.stdout.write((recording / "stdout").read_text())
    sys.stdout.flush()
    sys.stderr.write((recording / "stderr").read_text())
    sys.stderr.flush()
    time.sleep(meta.get("delay_seconds", 0))
    return int(meta["exit_code"])


if __name__ == "__main__":
    sys.exit(_replay(sys.argv[1:]))
