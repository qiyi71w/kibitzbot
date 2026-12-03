"""Phase prompt templates.

Templates use ``{{name}}`` placeholders. A leading HTML comment carries attribution and
is not part of the prompt.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from importlib import resources

from kibitzbot.phases import Phase

_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
_HEADER = re.compile(r"\A<!--.*?-->\s*", re.DOTALL)


def render(phase: Phase, values: Mapping[str, object]) -> str:
    """The phase's prompt with every placeholder replaced; missing values raise ``KeyError``."""
    template = resources.files(__package__).joinpath(f"{phase}.md").read_text(encoding="utf-8")
    template = _HEADER.sub("", template)
    missing = set(_PLACEHOLDER.findall(template)) - set(values)
    if missing:
        raise KeyError(f"missing prompt values: {sorted(missing)}")
    return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), template)
