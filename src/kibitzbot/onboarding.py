"""Onboarding a repository: collect facts, then write a Project profile draft.

``collect_facts`` reads one repository through a ``RepoReader`` (the App's installation token,
or anonymous access to a public repository) and records only what the repository states:
languages, build manifests, CI workflow runners and commands, existing labels, agent and
contribution guides, issue templates. ``write_draft`` turns the facts into a profile draft, an
Exec image skeleton and a facts report. Nothing is guessed: the label map and the reproduction
platforms are left out of the draft, so it fails validation until someone fills them in.
Every output is a pure function of the facts, so the same repository state gives the same
files.
"""

from __future__ import annotations

import base64
import re
import textwrap
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from kibitzbot.github import GitHubApp, PublicGitHub, RepoReader, read_pages
from kibitzbot.profile import LABEL_MAP_KEYS

APP_SOURCE = "the kibitzbot App's installation token"
PUBLIC_SOURCE = "the public GitHub REST API without credentials"

IMAGES_DIR = "images"
"""Exec image definitions under the profiles directory (see ``kibitzbot.runtime.images``)."""

MAX_SCRIPT_LINES = 20
"""Lines of one multi-line ``run:`` script quoted in the facts report."""

_MANIFESTS = {
    "pom.xml": "Maven",
    "build.gradle": "Gradle",
    "build.gradle.kts": "Gradle",
    "settings.gradle": "Gradle",
    "settings.gradle.kts": "Gradle",
    "build.xml": "Ant",
    "package.json": "npm",
    "pyproject.toml": "Python",
    "setup.py": "Python",
    "setup.cfg": "Python",
    "requirements.txt": "Python",
    "cargo.toml": "Cargo",
    "go.mod": "Go",
    "global.json": ".NET SDK",
    "cmakelists.txt": "CMake",
    "makefile": "Make",
    "meson.build": "Meson",
    "gemfile": "Bundler",
    "composer.json": "Composer",
    "package.swift": "Swift Package Manager",
    "pubspec.yaml": "Dart/Flutter",
    "deno.json": "Deno",
}
_MANIFEST_SUFFIXES = {
    ".sln": ".NET solution",
    ".csproj": ".NET project",
    ".fsproj": ".NET project",
    ".vbproj": ".NET project",
    ".vcxproj": "MSBuild C++ project",
}
_OTHER_CI = (
    ".appveyor.yml",
    ".circleci/config.yml",
    ".gitlab-ci.yml",
    ".travis.yml",
    "Jenkinsfile",
    "appveyor.yml",
    "azure-pipelines.yml",
)
_AGENT_GUIDES = ("AGENTS.md", "GEMINI.md", "CLAUDE.md")
_WORKFLOWS = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
_ISSUE_TEMPLATES = re.compile(r"^\.github/ISSUE_TEMPLATE/[^/]+\.(ya?ml|md)$", re.IGNORECASE)
_MATRIX_REF = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")


@dataclass(frozen=True, slots=True)
class Label:
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class Job:
    name: str
    runners: tuple[str, ...]
    """``runs-on`` values, matrix references expanded; empty for a reusable-workflow call."""
    steps: tuple[str, ...]
    """``uses``/``run`` lines in order (a reusable-workflow call is one ``uses`` line)."""


@dataclass(frozen=True, slots=True)
class Workflow:
    path: str
    name: str
    triggers: tuple[str, ...]
    jobs: tuple[Job, ...]
    error: str | None = None
    """Why the file could not be read as a workflow; ``jobs`` is then empty."""


@dataclass(frozen=True, slots=True)
class IssueTemplate:
    path: str
    labels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RepoFacts:
    repo: str
    source: str
    default_branch: str
    commit: str
    private: bool
    fork_of: str | None
    archived: bool
    languages: tuple[tuple[str, int], ...]
    """``(language, bytes)``, largest first."""
    manifests: tuple[tuple[str, str], ...]
    """``(build system, path)``, sorted."""
    workflows: tuple[Workflow, ...]
    other_ci: tuple[str, ...]
    agent_guides: tuple[str, ...]
    contributing: tuple[str, ...]
    issue_templates: tuple[IssueTemplate, ...]
    labels: tuple[Label, ...]
    tree_truncated: bool

    @property
    def name(self) -> str:
        return self.repo.split("/", 1)[1]

    @property
    def image_name(self) -> str:
        return self.name.lower()

    def runner_jobs(self) -> dict[str, list[str]]:
        """Each runner and the ``workflow: job`` entries running on it."""
        jobs: dict[str, list[str]] = {}
        for workflow in self.workflows:
            for job in workflow.jobs:
                for runner in job.runners:
                    jobs.setdefault(runner, []).append(f"{_basename(workflow.path)}: {job.name}")
        return dict(sorted(jobs.items()))

    def runner_systems(self) -> list[str]:
        return sorted({runner_os(runner) for runner in self.runner_jobs()})

    def build_systems(self) -> list[str]:
        return sorted({system for system, _ in self.manifests}, key=str.casefold)

    def setup_steps(self) -> list[str]:
        """Distinct ``uses`` lines of toolchain setup actions across all workflows."""
        return sorted(
            {
                step
                for workflow in self.workflows
                for job in workflow.jobs
                for step in job.steps
                if step.startswith("uses ") and "setup" in step.split()[1].lower()
            }
        )


# Choosing how to read ------------------------------------------------------------------


@dataclass
class Readers:
    """The App when it is installed on a repository, otherwise anonymous public access."""

    app: GitHubApp | None
    public: PublicGitHub

    def for_repo(self, repo: str) -> tuple[RepoReader, str]:
        if self.app is not None and self.app.is_installed(repo):
            return self.app, APP_SOURCE
        return self.public, PUBLIC_SOURCE

    def close(self) -> None:
        if self.app is not None:
            self.app.close()
        self.public.close()


# Collecting ----------------------------------------------------------------------------


def collect_facts(reader: RepoReader, repo: str, source: str) -> RepoFacts:
    """Read the repository's default branch; one request per file read beyond the listing."""
    info = reader.get(repo, "")
    branch = info["default_branch"]
    languages = reader.get(repo, "/languages")
    labels = read_pages(reader, repo, "/labels")
    head = reader.get(repo, f"/branches/{branch}")["commit"]
    tree = reader.get(repo, f"/git/trees/{head['commit']['tree']['sha']}", {"recursive": "1"})
    blobs = {entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"}
    paths = sorted(blobs)

    def text(path: str) -> str:
        data = reader.get(repo, f"/git/blobs/{blobs[path]}")
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")

    parent = info.get("parent") or {}
    return RepoFacts(
        repo=info.get("full_name", repo),
        source=source,
        default_branch=branch,
        commit=head["sha"],
        private=bool(info.get("private")),
        fork_of=parent.get("full_name") if info.get("fork") else None,
        archived=bool(info.get("archived")),
        languages=tuple(sorted(languages.items(), key=lambda item: (-item[1], item[0]))),
        manifests=tuple(
            sorted(
                ((system, path) for path in paths if (system := _manifest(path))),
                key=lambda item: (item[0].casefold(), item[1]),
            )
        ),
        workflows=tuple(parse_workflow(p, text(p)) for p in paths if _WORKFLOWS.match(p)),
        other_ci=tuple(p for p in paths if p in _OTHER_CI),
        agent_guides=tuple(p for p in paths if PurePosixPath(p).name in _AGENT_GUIDES),
        contributing=tuple(p for p in paths if _is_contributing(p)),
        issue_templates=tuple(
            IssueTemplate(p, _template_labels(p, text(p)))
            for p in paths
            if _ISSUE_TEMPLATES.match(p) and PurePosixPath(p).stem.lower() != "config"
        ),
        labels=tuple(
            sorted(
                (Label(item["name"], (item.get("description") or "").strip()) for item in labels),
                key=lambda label: label.name.casefold(),
            )
        ),
        tree_truncated=bool(tree.get("truncated")),
    )


def _manifest(path: str) -> str | None:
    name = PurePosixPath(path).name.lower()
    return _MANIFESTS.get(name) or _MANIFEST_SUFFIXES.get(PurePosixPath(name).suffix)


def _is_contributing(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.stem.upper() == "CONTRIBUTING" and str(pure.parent) in (".", ".github", "docs")


def _template_labels(path: str, text: str) -> tuple[str, ...]:
    """Labels an issue form (YAML) or a Markdown template's front matter applies."""
    if path.lower().endswith(".md"):
        parts = text.split("---", 2)
        text = parts[1] if text.startswith("---") and len(parts) == 3 else ""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return ()
    labels = data.get("labels") if isinstance(data, Mapping) else None
    if isinstance(labels, str):
        labels = labels.split(",")
    if not isinstance(labels, list):
        return ()
    return tuple(str(label).strip() for label in labels if str(label).strip())


def parse_workflow(path: str, text: str) -> Workflow:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return Workflow(path, "", (), (), error=f"not valid YAML ({_one_line(str(exc))})")
    if not isinstance(data, Mapping) or not isinstance(data.get("jobs"), Mapping):
        return Workflow(path, "", (), (), error="no jobs")
    # YAML 1.1 reads the bare key ``on`` as true.
    on = data.get("on", data.get(True))
    if isinstance(on, str):
        triggers: tuple[str, ...] = (on,)
    elif isinstance(on, Mapping | list):
        triggers = tuple(str(key) for key in on)
    else:
        triggers = ()
    jobs = tuple(
        _job(str(job_id), job) for job_id, job in data["jobs"].items() if isinstance(job, Mapping)
    )
    return Workflow(path, str(data.get("name") or ""), triggers, jobs)


def _job(job_id: str, job: Mapping[str, Any]) -> Job:
    if "uses" in job:
        return Job(job_id, (), (f"uses {job['uses']}",))
    steps = []
    for step in job.get("steps") or ():
        if not isinstance(step, Mapping):
            continue
        if "uses" in step:
            line = f"uses {step['uses']}"
            options = step.get("with")
            if "setup" in str(step["uses"]).lower() and isinstance(options, Mapping):
                line += " (" + ", ".join(f"{k}={_one_line(str(v))}" for k, v in options.items())
                line += ")"
            steps.append(line)
        elif "run" in step:
            shell = f" ({step['shell']})" if step.get("shell") else ""
            steps.append(f"run{shell}: {_script(str(step['run']))}")
    return Job(job_id, _runners(job), tuple(steps))


def _runners(job: Mapping[str, Any]) -> tuple[str, ...]:
    value = job.get("runs-on")
    if isinstance(value, Mapping):
        value = value.get("labels", value.get("group", ""))
    if isinstance(value, list):
        value = "[" + ", ".join(str(v) for v in value) + "]"
    if value is None:
        return ()
    runner = str(value)
    match = _MATRIX_REF.search(runner)
    matrix = (job.get("strategy") or {}).get("matrix")
    if match is None or not isinstance(matrix, Mapping):
        return (runner,)
    key = match.group(1)
    listed = matrix.get(key)
    values = list(listed) if isinstance(listed, list) else []
    values += [
        entry[key]
        for entry in matrix.get("include") or ()
        if isinstance(entry, Mapping) and key in entry
    ]
    if not values:
        return (runner,)
    return tuple(dict.fromkeys(runner.replace(match.group(0), str(v)) for v in values))


def _script(text: str) -> str:
    lines = text.strip().splitlines()
    if len(lines) <= 1:
        return text.strip()
    shown = lines[:MAX_SCRIPT_LINES]
    more = len(lines) - len(shown)
    block = "|\n" + "\n".join(f"  {line}" for line in shown)
    return block + (f"\n  … {more} more lines" if more else "")


def _one_line(text: str) -> str:
    return " ".join(text.split())


def runner_os(runner: str) -> str:
    """The OS family of a runner label: linux, windows, macos or unknown."""
    low = runner.lower()
    if "windows" in low:
        return "windows"
    if "macos" in low or "mac-" in low:
        return "macos"
    if "ubuntu" in low or "linux" in low:
        return "linux"
    return "unknown"


# Writing -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DraftFiles:
    profile: Path
    report: Path
    image: Path
    image_written: bool
    """False when an image definition of that name already existed and was kept."""


def write_draft(facts: RepoFacts, profiles_dir: Path) -> DraftFiles:
    """Write ``<owner>/<name>.yaml``, ``<owner>/<name>.facts.md`` and, unless it exists,
    ``images/<name>/Dockerfile`` under ``profiles_dir``. Refuses to replace a profile or report."""
    owner = facts.repo.split("/", 1)[0]
    profile = profiles_dir / owner / f"{facts.name}.yaml"
    report = profiles_dir / owner / f"{facts.name}.facts.md"
    image = profiles_dir / IMAGES_DIR / facts.image_name
    for path in (profile, report):
        if path.exists():
            raise FileExistsError(f"{path} already exists")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(render_profile(facts), encoding="utf-8")
    report.write_text(render_report(facts), encoding="utf-8")
    image_written = not image.exists()
    if image_written:
        image.mkdir(parents=True)
        (image / "Dockerfile").write_text(render_dockerfile(facts), encoding="utf-8")
    return DraftFiles(profile, report, image, image_written)


def render_profile(facts: RepoFacts) -> str:
    platforms = _comment(
        "PENDING reproduction_platforms: the platforms this project's issues need, e.g. "
        "[linux]. Only linux can run commands in v1. CI runner OS: "
        + (", ".join(facts.runner_systems()) or "no workflows found")
        + "."
    )
    label_map = _comment(
        "PENDING label_map: map each of "
        + ", ".join(sorted(LABEL_MAP_KEYS))
        + " to one of the repository's existing labels (listed in the facts report) or to "
        "null. Several keys may share a label; platform, module and workflow labels stay out "
        "of the map. The operator confirms the mapping."
    )
    return f"""\
# Project profile DRAFT for {facts.repo}, written by `kibitz profile draft` from
# {facts.name}.facts.md (branch {facts.default_branch} at {facts.commit}).
# It fails `kibitz profile validate` until every PENDING item is settled; the onboarding
# guide (docs/profiles.md) says how and which items need the operator.
repo: {facts.repo}
# Built from images/{facts.image_name}/ (a static-analysis skeleton; see its PENDING note).
exec_image: {facts.image_name}
{platforms}
{label_map}
label_map: {{}}
write_stage: shadow
reply_language: null
triage_maintainer_issues: false
phase_models: {{}}
# PENDING build_hints: build and test commands for the prompt (CI commands are in the report).
build_hints: ""
pr_review: false
"""


def render_dockerfile(facts: RepoFacts) -> str:
    found = []
    if facts.manifests:
        found.append("build manifests: " + ", ".join(facts.build_systems()))
    if facts.setup_steps():
        setup = (step.removeprefix("uses ") for step in facts.setup_steps())
        found.append("CI setup steps: " + ", ".join(setup))
    toolchain = "; ".join(found) or "no build manifests or CI setup steps found"
    note = _comment(
        "PENDING: as is, this image only supports static analysis (shell, git, ripgrep, "
        f"Python). To reproduce issues, add the toolchain the project builds with ({toolchain}) "
        "and list the hosts its build downloads from in egress.txt next to this file. Keep "
        "bash, coreutils and the uid 10001 user: the runtime relies on them."
    )
    return f"""\
# Exec image skeleton for {facts.repo}, written by `kibitz profile draft`.
{note}
{_STATIC_ANALYSIS_IMAGE}"""


def _comment(text: str) -> str:
    return textwrap.fill(
        text,
        width=92,
        initial_indent="# ",
        subsequent_indent="# ",
        break_long_words=False,
        break_on_hyphens=False,
    )


_STATIC_ANALYSIS_IMAGE = """\
FROM debian:trixie-slim

RUN set -eu; \\
    apt-get update; \\
    apt-get install -y --no-install-recommends \\
      bash ca-certificates coreutils git python3 ripgrep; \\
    rm -rf /var/lib/apt/lists/*; \\
    useradd --uid 10001 --no-create-home --home-dir /tmp --shell /bin/bash exec

ENV LANG=C.UTF-8
USER 10001
WORKDIR /work
CMD ["bash"]
"""


def render_report(facts: RepoFacts) -> str:
    out: list[str] = [f"# Onboarding facts: {facts.repo}", ""]
    kind = "private" if facts.private else "public"
    if facts.fork_of:
        kind += f", fork of {facts.fork_of}"
    if facts.archived:
        kind += ", archived"
    out += [
        f"Collected by `kibitz profile draft` through {facts.source}, from branch "
        f"`{facts.default_branch}` at commit `{facts.commit}`. Repository: {kind}.",
        "",
    ]
    if facts.tree_truncated:
        out += [
            "**The file listing was truncated by GitHub; files below may be incomplete.**",
            "",
        ]

    out += ["## Languages", ""]
    total = sum(size for _, size in facts.languages)
    if total:
        out += ["| Language | Share |", "|---|---|"]
        out += [f"| {lang} | {size / total:.1%} |" for lang, size in facts.languages]
    else:
        out.append("None detected.")
    out += ["", "## Build manifests", ""]
    out += _bullets(f"{system}: `{path}`" for system, path in facts.manifests)

    out += ["", "## CI", "", "### Runners", ""]
    runners = facts.runner_jobs()
    if runners:
        out += ["| Runner | OS | Jobs |", "|---|---|---|"]
        out += [
            f"| `{runner}` | {runner_os(runner)} | {_cell('; '.join(jobs))} |"
            for runner, jobs in runners.items()
        ]
    else:
        out.append("None.")
    out += ["", "### Workflows", ""]
    if not facts.workflows:
        out += ["No GitHub Actions workflows.", ""]
    for workflow in facts.workflows:
        title = f"`{workflow.path}`" + (f" ({workflow.name})" if workflow.name else "")
        out += [f"#### {title}", ""]
        if workflow.error:
            out += [f"Not read: {workflow.error}.", ""]
            continue
        out += [f"Triggers: {', '.join(workflow.triggers) or 'none'}.", ""]
        for job in workflow.jobs:
            where = ", ".join(f"`{r}`" for r in job.runners) or "reusable workflow"
            out += [f"- `{job.name}` on {where}", "", "  ```text"]
            out += [f"  {line}".rstrip() for step in job.steps for line in step.splitlines()]
            out += ["  ```", ""]
    out += ["Other CI configuration: " + (", ".join(f"`{p}`" for p in facts.other_ci) or "none.")]

    out += ["", "## Agent and contribution guides", ""]
    for guide in _AGENT_GUIDES:
        found = [p for p in facts.agent_guides if PurePosixPath(p).name == guide]
        out.append(f"- {guide}: " + (", ".join(f"`{p}`" for p in found) or "none"))
    out.append("- CONTRIBUTING: " + (", ".join(f"`{p}`" for p in facts.contributing) or "none"))

    out += ["", "## Issue templates", ""]
    if facts.issue_templates:
        out += ["| Template | Labels it applies |", "|---|---|"]
        out += [
            f"| `{t.path}` | {_cell(', '.join(t.labels)) or 'none'} |"
            for t in facts.issue_templates
        ]
    else:
        out.append("None.")

    out += ["", f"## Labels ({len(facts.labels)})", ""]
    if facts.labels:
        out += ["| Label | Description |", "|---|---|"]
        out += [f"| `{label.name}` | {_cell(label.description)} |" for label in facts.labels]
    else:
        out.append("None.")

    out += ["", "## Pending in the draft", ""]
    out += [
        "- `label_map`: not derived from these facts. Map each of "
        + ", ".join(f"`{k}`" for k in sorted(LABEL_MAP_KEYS))
        + " to an existing label above, or to null. Several keys may share a label (Replay "
        "compares labels, not Classifications); platform, module and workflow labels stay out "
        "of the map. The operator confirms the mapping.",
        "- `reproduction_platforms`: CI runner OS "
        + (", ".join(facts.runner_systems()) or "none found")
        + "; the platforms the project's issues need are a decision, not a fact.",
        f"- Exec image `images/{facts.image_name}/`: static-analysis skeleton; the toolchain "
        "for reproduction is not added.",
        "- `build_hints`: empty; the CI commands above are the starting point.",
        "- `reply_language`, `triage_maintainer_issues`, `phase_models`: defaults written "
        "(follow the issue, no, account defaults); confirm with the operator.",
        "",
    ]
    return "\n".join(out)


def _bullets(items: Iterable[str]) -> list[str]:
    lines = [f"- {item}" for item in items]
    return lines or ["None."]


def _cell(text: str) -> str:
    return _one_line(text).replace("|", "\\|")


def _basename(path: str) -> str:
    return PurePosixPath(path).name
