"""Load a workflow fake runner script from YAML, for ``serve`` with ``[runner] kind = "fake"``.

The file is a list; each entry scripts one phase call::

    - phase: classification          # classification | reproduction | follow_up
      verdict: {...}                 # full Verdict object, checked against the phase schema
      audit: not_applicable          # passed | failed | not_applicable (default)
    - phase: reproduction
      error_kind: soft_denied        # a failed phase instead of a Verdict

``audit: failed`` on a Reproduction entry downgrades the Verdict like the real audit does;
on a Classification entry it is the failed static evidence audit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from kibitzbot.phases import AuditStatus, ErrorKind, Phase
from kibitzbot.runner import PhaseOutcome
from kibitzbot.testing.fake_runner import audit_failed, failed, succeeded
from kibitzbot.verdict import ReproductionVerdict, parse_verdict, schema_for, validation_errors


def load_runner_script(path: Path) -> list[tuple[Phase, PhaseOutcome]]:
    entries = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: runner script must be a non-empty list")
    return [_entry(path, index, entry) for index, entry in enumerate(entries)]


def _entry(path: Path, index: int, entry: Any) -> tuple[Phase, PhaseOutcome]:
    where = f"{path} entry {index}"
    if not isinstance(entry, dict) or "phase" not in entry:
        raise ValueError(f"{where}: needs a 'phase'")
    phase = Phase(entry["phase"])
    if "error_kind" in entry:
        return phase, failed(ErrorKind(entry["error_kind"]))
    data = entry.get("verdict")
    problems = validation_errors(schema_for(phase), data)
    if problems:
        raise ValueError(f"{where}: verdict does not match the schema: {'; '.join(problems)}")
    verdict = parse_verdict(phase, data)
    audit = AuditStatus(entry.get("audit", AuditStatus.NOT_APPLICABLE))
    if audit is AuditStatus.FAILED:
        if isinstance(verdict, ReproductionVerdict):
            return phase, audit_failed(verdict)
        return phase, PhaseOutcome(succeeded(verdict).result, AuditStatus.FAILED, None, None)
    return phase, succeeded(verdict, audit=audit)
