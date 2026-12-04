"""Image definitions and their tags.

Three kinds of image take part in a run:

- the Harness image (pinned agy) and the infra image (egress proxy, MCP relay), defined in
  this package under ``images/``;
- the project's Exec image. A profile's ``exec_image`` naming a directory under
  ``profiles/images/`` (ADR 0005: image definitions live next to the profiles) is built
  from that directory, whose ``egress.txt`` lists the hosts the Exec container may reach.
  Any other value is used as an image reference as is, with no egress at all.

Built images are tagged ``<repository>:<content hash>`` and labelled as kibitzbot's, so a
changed definition gets a new tag and image pruning can tell current tags from old ones.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from kibitzbot.runtime.docker import MANAGED_LABEL, Docker

PACKAGE_IMAGES = Path(__file__).parent / "images"
PROFILE_IMAGES_DIR = "images"
"""Exec image definitions: ``<profiles_dir>/images/<name>/``."""
EGRESS_FILE = "egress.txt"


@dataclass(frozen=True, slots=True)
class ImageDefinition:
    repository: str
    context: Path

    @property
    def tag(self) -> str:
        return f"{self.repository}:{content_hash(self.context)}"


@dataclass(frozen=True, slots=True)
class ExecImage:
    ref: str
    egress: tuple[str, ...]
    """Hosts reachable through the Exec network's proxy; empty means no egress."""
    definition: ImageDefinition | None


def harness_definition() -> ImageDefinition:
    return ImageDefinition("kibitz-harness", PACKAGE_IMAGES / "harness")


def infra_definition() -> ImageDefinition:
    return ImageDefinition("kibitz-infra", PACKAGE_IMAGES / "infra")


def exec_image(name: str, profiles_dir: Path) -> ExecImage:
    context = profiles_dir / PROFILE_IMAGES_DIR / name
    if "/" in name or ":" in name or not (context / "Dockerfile").is_file():
        return ExecImage(ref=name, egress=(), definition=None)
    definition = ImageDefinition(f"kibitz-exec-{name}", context)
    return ExecImage(definition.tag, read_egress(context / EGRESS_FILE), definition)


def exec_definitions(profiles_dir: Path) -> list[ImageDefinition]:
    root = profiles_dir / PROFILE_IMAGES_DIR
    if not root.is_dir():
        return []
    return [
        ImageDefinition(f"kibitz-exec-{d.name}", d)
        for d in sorted(root.iterdir())
        if (d / "Dockerfile").is_file()
    ]


def read_egress(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        return ()
    hosts = (line.split("#", 1)[0].strip() for line in path.read_text("utf-8").splitlines())
    return tuple(h for h in hosts if h)


def content_hash(context: Path) -> str:
    """Short hash of every file under ``context`` (relative path and bytes)."""
    digest = hashlib.sha256()
    for path in sorted(
        p for p in context.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    ):
        digest.update(path.relative_to(context).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()[:12]


def ensure(docker: Docker, definition: ImageDefinition) -> str:
    """Build the image unless its tag exists; returns the tag."""
    tag = definition.tag
    if not docker.exists("image", tag):
        docker(
            "build",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--tag",
            tag,
            str(definition.context),
            timeout=3600,
        )
    return tag
