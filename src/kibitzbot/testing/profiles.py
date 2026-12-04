"""Profiles built in code for runtime smoke tests (no YAML loading, no label check)."""

from __future__ import annotations

from kibitzbot.profile import NEEDS_INFO, Platform, ProjectProfile, WriteStage
from kibitzbot.verdict import Primary

LIZZIEYZY_NEXT = "wimi321/lizzieyzy-next"


def lizzieyzy_next_test_profile() -> ProjectProfile:
    """Minimal profile for runtime smoke runs on lizzieyzy-next: Linux, its Exec image,
    shadow stage, labels named like the primaries."""
    return ProjectProfile(
        repo=LIZZIEYZY_NEXT,
        exec_image="lizzieyzy-next",
        reproduction_platforms=(Platform.LINUX, Platform.WINDOWS, Platform.MACOS),
        label_map={**{p.value: p.value for p in Primary}, NEEDS_INFO: None},
        write_stage=WriteStage.SHADOW,
        build_hints=(
            "Java 17 sources built with Maven (`mvn -B -Dfmt.skip=true test`); unit tests use "
            "JUnit 5. GUI code needs a display: run it under `xvfb-run`."
        ),
    )
