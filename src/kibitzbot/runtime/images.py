"""Image definitions and their tags.

Three kinds of image take part in a run:

- the Harness image (pinned agy) and the infra image (egress proxy, MCP relay), defined in
  this package under ``images/``;
- the project's Exec image. A profile's ``exec_image`` naming a directory under
  ``profiles/images/`` (ADR 0005: image definitions live next to the profiles) is built
  from that directory, whose ``egress.txt`` lists the hosts the Exec container may reach.
  Any other value is used as an image reference as is, with no egress at all.

Built images are tagged ``<prefix>-<name>:<content hash>`` and labelled as kibitzbot's and
as the instance's (``PREFIX_LABEL``), so a changed definition gets a new tag and image
pruning can tell current tags from old ones, among the instance's own images only. The
prefix (``RuntimeConfig.prefix``) names everything an instance creates on the daemon;
instances sharing a daemon have different prefixes (their store volumes already need it),
so no instance replaces or removes another's tags.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from kibitzbot.runtime.docker import MANAGED_LABEL, Docker

DEFAULT_PREFIX = "kibitz"
PREFIX_LABEL = "org.kibitzbot.prefix"
"""Label carrying the prefix of the instance that built an image."""
PACKAGE_IMAGES = Path(__file__).parent / "images"
PROFILE_IMAGES_DIR = "images"
"""Exec image definitions: ``<profiles_dir>/images/<name>/``."""
EGRESS_FILE = "egress.txt"


class DefinitionChanged(RuntimeError):
    """An Exec image definition no longer has the content recorded for it (a candidate
    profile's definition changed or was removed after its Replay job was queued)."""


@dataclass(frozen=True, slots=True)
class ImageDefinition:
    prefix: str
    name: str
    context: Path

    @property
    def tag(self) -> str:
        return tag_for(self.prefix, self.name, content_digest(self.context))


def tag_for(prefix: str, name: str, digest: str) -> str:
    """The tag of the image ``name`` built from a definition with content ``digest``."""
    return f"{prefix}-{name}:{digest[:12]}"


def exec_tag(prefix: str, name: str, digest: str) -> str:
    """The tag of the Exec image built from definition ``name`` with content ``digest``."""
    return tag_for(prefix, f"exec-{name}", digest)


@dataclass(frozen=True, slots=True)
class ExecImage:
    ref: str
    egress: tuple[str, ...]
    """Hosts reachable through the Exec network's proxy; empty means no egress."""
    definition: ImageDefinition | None


def harness_definition(prefix: str) -> ImageDefinition:
    return ImageDefinition(prefix, "harness", PACKAGE_IMAGES / "harness")


def infra_definition(prefix: str) -> ImageDefinition:
    return ImageDefinition(prefix, "infra", PACKAGE_IMAGES / "infra")


def exec_image(name: str, profiles_dir: Path, prefix: str = DEFAULT_PREFIX) -> ExecImage:
    context = profiles_dir / PROFILE_IMAGES_DIR / name
    if "/" in name or ":" in name or not (context / "Dockerfile").is_file():
        return ExecImage(ref=name, egress=(), definition=None)
    definition = ImageDefinition(prefix, f"exec-{name}", context)
    return ExecImage(definition.tag, read_egress(context / EGRESS_FILE), definition)


def exec_definitions(profiles_dir: Path, prefix: str) -> list[ImageDefinition]:
    root = profiles_dir / PROFILE_IMAGES_DIR
    if not root.is_dir():
        return []
    return [
        ImageDefinition(prefix, f"exec-{d.name}", d)
        for d in sorted(root.iterdir())
        if (d / "Dockerfile").is_file()
    ]


def read_egress(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        return ()
    hosts = (line.split("#", 1)[0].strip() for line in path.read_text("utf-8").splitlines())
    return tuple(h for h in hosts if h)


def definition_digest(image: ExecImage) -> str | None:
    """Content digest of the definition ``image`` is built from; ``None`` for an image
    reference used as is."""
    return content_digest(image.definition.context) if image.definition is not None else None


def content_digest(context: Path) -> str:
    """SHA-256 of every file under ``context`` (relative path and bytes); the image tag
    carries its first 12 hex digits."""
    digest = hashlib.sha256()
    for path in sorted(
        p for p in context.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    ):
        digest.update(path.relative_to(context).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def ensure(docker: Docker, definition: ImageDefinition) -> str:
    """Build the image unless its tag exists; returns the tag."""
    tag = definition.tag
    if not docker.exists("image", tag):
        docker(
            "build",
            "--label",
            f"{MANAGED_LABEL}=true",
            "--label",
            f"{PREFIX_LABEL}={definition.prefix}",
            "--tag",
            tag,
            str(definition.context),
            timeout=3600,
        )
    return tag
