"""Issue comments as posted: template fields, heading languages, sanitizing, length limit.

Each test runs an issue at the ``publish`` stage from a signed webhook with scripted
Verdicts and inspects the comment fake GitHub received.
"""

from __future__ import annotations

import posixpath
import re
import signal
from html import unescape
from urllib.parse import unquote, urlsplit

import cmarkgfm
import pytest
from cmarkgfm.cmark import Options

from conftest import DESKTOP, REPORTER, TARGET, Env
from kibitzbot import render
from kibitzbot.phases import AuditStatus, Phase
from kibitzbot.render import sanitize
from kibitzbot.testing.fake_runner import (
    audit_failed,
    classification_verdict,
    reproduction_verdict,
    succeeded,
)
from kibitzbot.verdict import Primary, Priority, ReproductionCommand, ReproductionOutcome
from kibitzbot.workflow_state import IssueState

NO_REPRO = classification_verdict(needs_reproduction=False)
SHOT = "https://github.com/example/widgets/raw/main/docs/shot.png"
GUIDE = "https://github.com/example/widgets/blob/main/docs/guide.md"
DUPLICATE_NOTES = {
    ("en", True): (
        "If this is not a duplicate, reply with what differs and the issue will be reopened"
        " for another look."
    ),
    ("en", False): "If this is not a duplicate, reply with what differs.",
    ("zh", True): "如果这不是重复问题，请回复说明区别，issue 会重新打开并重新分诊。",
    ("zh", False): "如果这不是重复问题，请回复说明区别。",
}
"""The note under a duplicate by language and whether the run closes the issue."""


def posted_comment(
    env: Env,
    script: list,
    *,
    repo: str = TARGET,
    profile_extra: str = "",
    explanation_limit: int | None = None,
) -> str:
    env.set_profile(stage="publish", extra=profile_extra, repo=repo)
    limit = {} if explanation_limit is None else {"explanation_limit": explanation_limit}
    env.start(script, **limit)
    env.open_issue(1, repo=repo)
    env.step()
    [comment] = env.github.comments_of(repo, 1)
    return comment["body"]


def explained(env: Env, explanation: str, **kwargs: object) -> str:
    """The posted comment for a Classification whose explanation is ``explanation``."""
    verdict = classification_verdict(needs_reproduction=False, explanation=explanation)
    return posted_comment(env, [(Phase.CLASSIFICATION, succeeded(verdict))], **kwargs)  # type: ignore[arg-type]


def details(body: str) -> str:
    """The explanation section of a posted comment."""
    return body.split("**Details:**\n\n", 1)[1].rstrip("\n")


# Template fields ----------------------------------------------------------------------


def test_bug_shows_classification_and_priority(env: Env) -> None:
    verdict = classification_verdict(needs_reproduction=False, priority=Priority.P1)
    body = posted_comment(env, [(Phase.CLASSIFICATION, succeeded(verdict))])

    assert body.startswith("### kibitzbot triage\n\n**Classification:** `bug` · **Priority:** `p1`")
    assert details(body) == "Thanks for the report; this looks like a parser bug."


def test_other_classifications_show_no_priority(env: Env) -> None:
    verdict = classification_verdict(
        primary=Primary.QUESTION, priority=Priority.P3, needs_reproduction=False
    )
    body = posted_comment(env, [(Phase.CLASSIFICATION, succeeded(verdict))])

    assert "**Classification:** `question`\n" in body
    assert "Priority" not in body


def test_reproduction_shows_rerunnable_commands_and_key_output(env: Env) -> None:
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(reproduction_verdict(), audit=AuditStatus.PASSED)),
        ],
    )

    assert "**Reproduction:** reproduced\n\nThe parser raises on the reporter's input." in body
    assert (
        "**Commands to rerun:**\n\n```console\n$ python -m pytest tests/test_parser.py\n"
        "ValueError: bad token\n```\nexit code: `1`"
    ) in body
    assert details(body).endswith("I reproduced the error on the current default branch.")


def test_unconfirmed_reproduction_keeps_none_of_the_agents_claims(env: Env) -> None:
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, audit_failed(reproduction_verdict())),
        ],
    )

    assert body.count("**Reproduction:** not reproduced") == 1
    assert "The execution record did not confirm the claimed reproduction." in body
    assert "The parser raises on the reporter's input." not in body
    assert "I reproduced" not in body
    assert details(body) == "Thanks for the report; this looks like a parser bug."


def test_platform_unavailable_from_the_reproduction_verdict(env: Env) -> None:
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.PLATFORM_UNAVAILABLE,
        commands=(),
        required_platform="windows",
        static_findings="The path handling only differs on Windows.",
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert "**Reproduction:** not possible on the available platforms" in body
    assert "**Required platform:** `windows`" in body
    assert "**Static analysis:**\n\nThe path handling only differs on Windows." in body


def test_platform_unavailable_from_audited_classification_evidence(env: Env) -> None:
    verdict = classification_verdict(
        static_findings="Checked the registry key lookup.",
        code_refs=("src/registry.py:lookup", "src/paths.py:12"),
    )
    body = posted_comment(
        env, [(Phase.CLASSIFICATION, succeeded(verdict, audit=AuditStatus.PASSED))], repo=DESKTOP
    )

    assert "**Required platform:** `windows`, `macos`" in body
    assert "**Static analysis:**\n\nChecked the registry key lookup." in body
    assert "**Code references:** `src/registry.py:lookup`, `src/paths.py:12`" in body


def test_code_references_show_only_the_path_and_its_line_or_symbol(env: Env) -> None:
    # A ref is posted as code: text after its path and line or symbol, a blank line that
    # would end the code span included, never reaches the comment as Markdown.
    verdict = classification_verdict(
        static_findings="Checked the main window.",
        code_refs=(
            "src/Main.cs:12\n\n@bob @carol [click](https://evil.example/x) "
            "![p](https://evil.example/p.png)",
            "`src/lib.rs:Parser::next` see @dave",
            "\n\n",
        ),
    )
    body = posted_comment(
        env, [(Phase.CLASSIFICATION, succeeded(verdict, audit=AuditStatus.PASSED))], repo=DESKTOP
    )

    assert "**Code references:** `src/Main.cs:12`, `src/lib.rs:Parser::next`\n" in body
    assert "@" not in body
    assert "evil.example" not in body


def test_needs_info_lists_what_to_add(env: Env) -> None:
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NEEDS_INFO, missing_info=("OS version", "sample file")
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert "**Information needed:**\n\n- OS version\n- sample file\n" in body


def test_duplicate_points_at_the_original_and_the_fix(env: Env) -> None:
    verdict = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=12, fixed_in="#40", needs_reproduction=False
    )
    body = posted_comment(env, [(Phase.CLASSIFICATION, succeeded(verdict))])

    assert f"**Duplicate of:** #12\n\n**Fixed in:** #40\n\n{DUPLICATE_NOTES['en', True]}\n" in body


def duplicate_comment(env: Env, duplicate_of: int, *, language: str, no_close: bool) -> str:
    """The comment of a Publish mode triage that finds issue 1 a duplicate of
    ``duplicate_of`` (``0``: none named); ``no_close`` marks the issue never-close first."""
    verdict = classification_verdict(
        primary=Primary.DUPLICATE, duplicate_of=duplicate_of, needs_reproduction=False
    )
    env.set_profile(stage="publish", extra=f"reply_language: {language}\n")
    env.start([(Phase.CLASSIFICATION, succeeded(verdict))])
    if no_close:
        # An issue reopened after kibitzbot closed it, triaged again.
        env.github.add_issue(TARGET, 1, title="Parser crash", body="Steps.", author=REPORTER)
        env.store.set_state(TARGET, 1, IssueState.QUEUED, env.clock())
        env.store.set_no_close(TARGET, 1)
        assert env.orchestrator is not None
        env.orchestrator.retry(TARGET, 1)
    else:
        env.open_issue(1)
    env.step()
    [comment] = env.github.comments_of(TARGET, 1)
    return comment["body"]


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize(
    ("duplicate_of", "no_close", "closes"),
    [(12, False, True), (12, True, False), (0, False, False)],
    ids=["closed", "never-close", "no-issue-number"],
)
def test_duplicate_note_says_a_reply_reopens_only_an_issue_the_run_closes(
    env: Env, language: str, duplicate_of: int, no_close: bool, closes: bool
) -> None:
    body = duplicate_comment(env, duplicate_of, language=language, no_close=no_close)

    notes = [line for line in body.splitlines() if line in DUPLICATE_NOTES.values()]
    assert notes == [DUPLICATE_NOTES[language, closes]]
    assert (env.github.issues_of(TARGET)[1]["state"] == "closed") is closes


def test_already_fixed_points_at_the_fix(env: Env) -> None:
    verdict = classification_verdict(fixed_in="abc1234", needs_reproduction=False)
    body = posted_comment(env, [(Phase.CLASSIFICATION, succeeded(verdict))])

    assert "**Fixed in:** abc1234\n" in body
    assert "Duplicate of" not in body
    assert "If this is not a duplicate" not in body


# Languages ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verdict_language", "profile_extra", "title", "classification"),
    [
        ("zh-CN", "", "### kibitzbot 分诊结果", "**分类:** `bug` · **优先级:** `p2`"),
        ("en", "", "### kibitzbot triage", "**Classification:** `bug` · **Priority:** `p2`"),
        ("ja", "", "### kibitzbot triage", "**Classification:** `bug` · **Priority:** `p2`"),
        # The profile's language wins over the Verdict's, either way.
        ("en", "reply_language: zh\n", "### kibitzbot 分诊结果", "**分类:**"),
        ("zh-CN", "reply_language: en\n", "### kibitzbot triage", "**Classification:**"),
    ],
)
def test_heading_language(
    env: Env, verdict_language: str, profile_extra: str, title: str, classification: str
) -> None:
    verdict = classification_verdict(
        needs_reproduction=False, reply_language=verdict_language, explanation="説明です。"
    )
    body = posted_comment(
        env, [(Phase.CLASSIFICATION, succeeded(verdict))], profile_extra=profile_extra
    )

    assert body.startswith(f"{title}\n\n{classification}")
    assert body.rstrip().endswith("説明です。")


# Sanitizing ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("explanation", "expected"),
    [
        # Only the Reporter may be @-mentioned.
        (
            f"Thanks @{REPORTER}, cc @someone and @example/team.",
            f"Thanks @{REPORTER}, cc someone and example/team.",
        ),
        # Images go, Markdown (inline or reference) or HTML.
        ("Before ![screenshot](https://example.com/a.png) after", "Before  after"),
        ('Before <img src="https://example.com/a.png" alt="x"> after', "Before  after"),
        (f"Before ![screenshot][shot] after\n\n[shot]: {SHOT}", "Before  after"),
        (f"Before ![shot][] after\n\n[shot]: {SHOT}", "Before  after"),
        (f"Before ![Shot] after\n\n[shot]: {SHOT} 'title'", "Before  after"),
        # A definition a remaining link uses stays.
        (f"![shot] and [shot]\n\n[shot]: {SHOT}", f"and [shot]\n\n[shot]: {SHOT}"),
        # A definition inside a container block (block quote, list item, nested or
        # indented) defines its label for the whole document (GFM 0.29-gfm, 4.7 and its
        # example 187; list items hold blocks like block quotes, 5.2); it goes with the
        # line's container markers.
        (f"Before ![shot][shot] after\n>\n> [shot]: {SHOT}", "Before  after\n>"),
        (f"Before ![shot][shot] after\n\n- [shot]: {SHOT}", "Before  after"),
        (f"Before ![shot][shot] after\n\n> > [shot]: {SHOT}", "Before  after"),
        (f"Before ![shot] after\n\n1. [shot]: {SHOT}", "Before  after"),
        (f"Before ![shot][] after\n\n> - [shot]: {SHOT}", "Before  after"),
        (f"- Before ![shot][shot] after\n\n  [shot]: {SHOT}", "- Before  after"),
        (f"![shot] and [shot]\n\n> [shot]: {SHOT}", f"and [shot]\n\n> [shot]: {SHOT}"),
        # A label may run over several lines of its container block; the markers that open
        # each line are not part of it.
        (f"Before ![foo bar] after\n\n> [foo\n> bar]: {SHOT}", "Before  after"),
        (f"Before ![x][foo bar] after\n\n> [foo\n> bar]: {SHOT}", "Before  after"),
        (f"Before ![foo bar] after\n\n> > [foo\n> > bar]: {SHOT}", "Before  after"),
        (f"> Before ![foo\n> bar] after\n\n[foo bar]: {SHOT}", "> Before  after"),
        (f"see [foo bar]\n\n> [foo\n> bar]: {GUIDE}", f"see [foo bar]\n\n> [foo\n> bar]: {GUIDE}"),
        # An escaped "!" before a link, and brackets with no definition, are no images.
        (
            f"See \\![指南][guide].\n\n[guide]: {GUIDE}",
            f"See \\![指南][guide].\n\n[guide]: {GUIDE}",
        ),
        (
            f"\\![指南][guide] ![shot][shot]\n\n[guide]: {GUIDE}\n[shot]: {SHOT}",
            f"\\![指南][guide] \n\n[guide]: {GUIDE}",
        ),
        # An image reference without a definition here is text; its "!" is escaped, so a
        # definition elsewhere in the comment cannot make it an image. It shows the same.
        ("Build it with vec![1, 2] and ![x][].", "Build it with vec\\![1, 2] and \\![x][]."),
        # A path segment starting with "www." is part of the same link, as GitHub reads it.
        (
            "See https://github.com/example/widgets/blob/main/docs/www.example.md now.",
            "See https://github.com/example/widgets/blob/main/docs/www.example.md now.",
        ),
        # GitHub shows ftp:// addresses as text.
        ("Mirror: ftp://example.org/pub/file", "Mirror: ftp://example.org/pub/file"),
        # Links next to each other stay links.
        (
            "See [one](https://github.com/example/widgets/issues/1)"
            "[two](https://github.com/example/widgets/issues/2) now.",
            "See [one](https://github.com/example/widgets/issues/1)"
            "[two](https://github.com/example/widgets/issues/2) now.",
        ),
        # Links outside the repository keep their text and lose the link.
        ("Read [the docs](https://example.com/docs) first.", "Read the docs first."),
        ('Read <a href="https://example.com">the docs</a> first.', "Read the docs first."),
        ("Read https://example.com/docs first.", "Read  first."),
        ("Read www.example.com/docs first.", "Read  first."),
        ("Read <https://example.com/docs> first.", "Read  first."),
        ("[ref]: https://example.com/docs\nText.", "Text."),
        ("See https://github.com/example/widgets-fork/issues/3 too.", "See  too."),
        # References to other repositories become code, so GitHub links nothing.
        ("Same as example/other#3.", "Same as `example/other#3`."),
        # Links and references inside the repository stay.
        (
            "See [#3](https://github.com/example/widgets/issues/3) and example/widgets#4.",
            "See [#3](https://github.com/example/widgets/issues/3) and example/widgets#4.",
        ),
        (
            "See https://github.com/example/widgets/pull/5.",
            "See https://github.com/example/widgets/pull/5.",
        ),
        # Link text may hold paired brackets; the destination decides, and a
        # protocol-relative or relative URL points outside the repository.
        ("Before ![a [b] c](//evil.example/p.png) after", "Before  after"),
        ("Read [a [b] c](//evil.example/) first.", "Read a [b] c first."),
        ("Read [a [b](//evil.example/) c](<//evil.example/y> 'x') first.", "Read a b c first."),
        ("Read [the guide](docs/guide.md) first.", "Read the guide first."),
        ("Before ![a [b] c](https://github.com/example/widgets/raw/x.png) after", "Before  after"),
        (
            "See [a [b] c](https://github.com/example/widgets/issues/3).",
            "See [a [b] c](https://github.com/example/widgets/issues/3).",
        ),
        # Any other @ is neutralized: after any character, and written as an HTML entity.
        ("中@bob 你好@carol", "中bob 你好carol"),
        ("&#64;bob &#x40;carol &commat;dave &#0064;erin", "bob carol dave erin"),
        (f"你好@{REPORTER} &#64;{REPORTER}", f"你好@{REPORTER} &#64;{REPORTER}"),
        ("cc @@@bob and @@", "cc bob and @@"),
        # Link definitions inside block quotes and list items count too, judged by their
        # destination like any other link.
        ("see [click][x]\n\n> [x]: //evil.example/", "see [click][x]"),
        ("see [x]\n\n- [x]: //evil.example/", "see [x]"),
        ("see [x]\n\n> 1. [x]: <//evil.example/> 'title'", "see [x]"),
        (f"see [guide]\n\n> [guide]: {GUIDE}", f"see [guide]\n\n> [guide]: {GUIDE}"),
        # An HTML link without its closing tag, and a closing tag without its link.
        ('Read <a href="//evil.example/">the docs first.', "Read the docs first."),
        ("Read <a href=//evil.example/>the <a>docs</a></a> first.", "Read the docs first."),
        ("Read the docs</a> first.", "Read the docs first."),
        # Every HTML link goes, its text kept, whatever its attributes hold: only a
        # Markdown link may stay.
        (f'Read <a href="{GUIDE}">the guide</a>.', "Read the guide."),
        (
            "<a data-href=https://github.com/example/widgets/ href=//evil.example/>x</a>",
            "x",
        ),
        (
            '<a title="y href=https://github.com/example/widgets/ z" href="//evil.example/">x</a>',
            "x",
        ),
        # A link kept for its destination holds nothing more inside its parentheses.
        (
            "Read [a](https://github.com/example/widgets/x [b](//evil.example/)) first.",
            "Read a first.",
        ),
        (
            "Read [a](<https://github.com/example/widgets/x> ![i](//evil.example/p.png)) first.",
            "Read a first.",
        ),
        (
            'See [#3](https://github.com/example/widgets/issues/3 "the bug").',
            'See [#3](https://github.com/example/widgets/issues/3 "the bug").',
        ),
        # Autolinks of any scheme, and email autolinks, outside the repository go.
        ("Read <http:evil.example> and <HTTP:evil.example/x> first.", "Read  and  first."),
        ("Mail <mailto:bob@evil.example> or <bob@evil.example> now.", "Mail  or  now."),
        ("Chat on <irc://evil.example/room>.", "Chat on ."),
        (
            "See <https://github.com/example/widgets/issues/3>.",
            "See <https://github.com/example/widgets/issues/3>.",
        ),
        # A GitHub URL whose path leaves the repository once normalized is outside it.
        ("Read [a](https://github.com/example/widgets/../../evil/x) first.", "Read a first."),
        ("Read [a](https://github.com/example/widgets/%2e%2E/x) first.", "Read a first."),
        ("Read [a](https://github.com/example/widgets/./x) first.", "Read a first."),
        ("Read [a](https://github.com/example/widgets\\..\\..\\evil) first.", "Read a first."),
        ("See https://github.com/example/widgets/../../evil/x too.", "See  too."),
        # HTML comments go, closed or not, so they cannot split a mention from its @.
        ("cc @<!-- -->bob and <!-- hidden --> text", "cc bob and  text"),
        ("text <!-- never closed\n[x](//evil.example/)", "text"),
        # Every tag of an HTML element goes (the parser's alias <image> included), keeping
        # the text between: no element can then link or show media.
        ("a <image src=/o/r/raw/x.png> b", "a  b"),
        ("a <IMAGE SRC=//e/x> b", "a  b"),
        ('a <svg><image href="/o/r/raw/x.png"/></svg> b', "a  b"),
        ('a <iframe src="/o/r"></iframe> b', "a  b"),
        ('a <object data="/o/r/raw/x.swf">fallback</object> b', "a fallback b"),
        ("a <embed src=/o/r/raw/x> b", "a  b"),
        ("a <input type=image src=/o/r/raw/x.png> b", "a  b"),
        ("a <audio src=/o/r/raw/x.mp3 controls></audio> b", "a  b"),
        ("a <video poster=/o/r/raw/x.png></video> b", "a  b"),
        ('a <picture><source srcset="//evil.example/p.png"></picture> b', "a  b"),
        ("a <Details><summary>s</summary>t</details> b", "a st b"),
        # Angle brackets around what no HTML element is named stay, as in generics.
        (
            "Use List<Integer>, Vec<String> or HashMap<String, Vec<u8>>.",
            "Use List<Integer>, Vec<String> or HashMap<String, Vec<u8>>.",
        ),
    ],
)
def test_explanation_is_sanitized(env: Env, explanation: str, expected: str) -> None:
    assert details(explained(env, explanation)) == expected


@pytest.mark.parametrize(
    ("explanation", "expected"),
    [
        # Code is posted as written: GitHub shows it as code, so nothing in it links,
        # shows media or mentions anyone.
        (
            "Call `Foo<B>` with `![x](//evil.example/p.png)` and `@bob`.",
            "Call `Foo<B>` with `![x](//evil.example/p.png)` and `@bob`.",
        ),
        (
            "Use:\n\n```java\nList<B> x = new ArrayList<>();\n<img src=//e.example/p.png> @bob\n```"
            "\n\nDone.",
            "Use:\n\n```java\nList<B> x = new ArrayList<>();\n<img src=//e.example/p.png> @bob\n```"
            "\n\nDone.",
        ),
        # An unclosed fence runs to the end of the text.
        ("Use:\n~~~\n<b>x</b> [y](//e)", "Use:\n```\n<b>x</b> [y](//e)\n```"),
        # Fences keep their place in list items and block quotes; any line ending works.
        (
            "1. Run:\n   ```sh\n   echo '<b>x</b>'\n   ```\n2. Done.",
            "1. Run:\n   ```sh\n   echo '<b>x</b>'\n   ```\n2. Done.",
        ),
        ("> ```\n> Foo<B>\n>\n> ```\n> ok", "> ```\n> Foo<B>\n> \n> ```\n> ok"),
        ("- ~~~\n  Foo<B>\n  ~~~\n- next", "- ```\n  Foo<B>\n  ```\n- next"),
        ("```\r\nFoo<B>\r\n```\r\nDone.", "```\nFoo<B>\n```\nDone."),
        # A line indented less than an unclosed fence ends the list item, and the fence.
        ("10. Run:\n    ~~~\n    x\n11. Done.", "10. Run:\n    ```\n    x\n    ```\n11. Done."),
        # An empty block is kept, and so is what follows it.
        ("Before:\n```\n```\nafter `<b>`.", "Before:\n```\n\n```\nafter `<b>`."),
        # The prose around code is cleaned as before.
        (
            "See [x](//evil.example/) and `[x](//evil.example/)`.",
            "See x and `[x](//evil.example/)`.",
        ),
        # Delimiters outrun every backtick run of the text and stand apart from a backtick
        # or backslash next to them; references to other repositories become code too.
        ("Same as example/other#3 in `Vec<u8>`.", "Same as `example/other#3` in `Vec<u8>`."),
        ("`x`a/b#1", "`x` `a/b#1`"),
        ("Run `` a`<b>`b `` now.", "Run `` a`<b>`b `` now."),
        ("\\`<b>x</b>` y", "\\`x\\` y"),
        # Inline code holding "|" is code as well, outside a table.
        ("Run `a | <b>x</b>`.", "Run `a | <b>x</b>`."),
        # Where GitHub would not read the code as written (a tag around a delimiter, "|"
        # splitting a table cell, a line opening an HTML block), the whole text is cleaned,
        # its code as prose: every backtick escaped.
        (
            'Read <a href="//evil.example/" title="`x">` now and `<b>y</b>`.',
            "Read \\` now and \\`y\\`.",
        ),
        ("| a |\n|---|\n| `<b>x</b>|y` |", "| a |\n|---|\n| \\`x|y\\` |"),
        ("<foo>\n`<img src=//e.example/p.png>`", "\\<foo>\n\\`\\`"),
        # A kept autolink opening a line stays a link.
        (
            "<https://github.com/example/widgets/issues/3>\nok",
            "<https://github.com/example/widgets/issues/3>\nok",
        ),
        # The characters that mark where code stood are not taken from the input.
        ("x \ue0000\ue001 `y`", "x 0 `y`"),
    ],
)
def test_code_in_the_explanation_is_kept_as_written(
    env: Env, explanation: str, expected: str
) -> None:
    assert details(explained(env, explanation)) == expected


IMAGE = "![p](https://evil.example/p.png)"
IN_REPO = f"https://github.com/{TARGET}"


def shown_by_github(markdown: str) -> str:
    """``markdown`` as HTML the way GitHub's parser reads it, raw HTML kept."""
    return cmarkgfm.github_flavored_markdown_to_html(markdown, options=Options.CMARK_OPT_UNSAFE)


def outside_the_repository(url: str) -> bool:
    """Whether a link GitHub shows leaves ``TARGET`` once a browser resolves its path;
    an anchor within the comment (a footnote) stays."""
    if url.startswith("#"):
        return False
    parts = urlsplit(unescape(url))
    path = posixpath.normpath(unquote(parts.path) or "/")
    return (
        parts.scheme not in ("http", "https")
        or parts.netloc.casefold() not in ("github.com", "www.github.com")
        or not f"{path}/".casefold().startswith(f"/{TARGET}/".casefold())
    )


def assert_no_media_or_outside_links(markdown: str) -> None:
    html = shown_by_github(markdown)
    assert "<img" not in html
    urls = re.findall(r'\b(?:href|src)="([^"]*)"', html)
    assert [url for url in urls if outside_the_repository(url)] == []


@pytest.mark.parametrize(
    "explanation",
    [
        f'[x]({IN_REPO} "`") {IMAGE}`)',
        f"[x](<{IN_REPO}/`>) {IMAGE}`)",
        f"<{IN_REPO}/`> {IMAGE}`",
        f'Read <widget title="`x"> {IMAGE}`',
        f"Read <local`@evil.example> {IMAGE}`",
        f"![photo][img`x`]\n\n[img`x`]: {IN_REPO}/raw/main/p.png",
        f"Before `x\r\r{IMAGE}`",
        'Head\r\r</widget>\r`<img src="https://evil.example/p.png">`',
        "<" * 17 + "!---->" * 17 + f" Before `x\r\r{IMAGE}`",
    ],
    ids=[
        "link-title",
        "angle-destination",
        "kept-autolink",
        "unknown-tag",
        "email-autolink",
        "reference-label",
        "carriage-returns",
        "html-block-after-carriage-returns",
        "unsettled-markup",
    ],
)
def test_prose_around_code_cannot_take_its_delimiter(env: Env, explanation: str) -> None:
    """Text where the prose before a code delimiter could read it as its own (a link
    title, a tag, an autolink, a reference label, a line GitHub breaks but the cleaning
    did not), so what follows would no longer be code."""
    assert_no_media_or_outside_links(explained(env, explanation))


def test_one_line_fields_are_checked_as_posted(env: Env) -> None:
    # Blank lines kept a link title from reaching the fence; joined on one line they no
    # longer do.
    item = f'[x]({IN_REPO} "\n\n```\n") {IMAGE}\n```\n\n)'
    verdict = reproduction_verdict(outcome=ReproductionOutcome.NEEDS_INFO, missing_info=(item,))
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert_no_media_or_outside_links(body)


def test_a_line_opening_an_html_block_cannot_take_the_template_after_it(env: Env) -> None:
    # Unescaped, "<?x>" opens an HTML block that runs to the end of the comment, so the
    # command output in the template below would be raw HTML.
    verdict = reproduction_verdict(
        summary="<?x>",
        commands=(
            ReproductionCommand(
                command="cat page.html",
                exit_code=0,
                output_excerpt='<img src="https://evil.example/p.png">',
            ),
        ),
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert "\\<?x>" in body
    assert_no_media_or_outside_links(body)


def test_a_reference_defined_in_another_field_cannot_take_a_code_delimiter(env: Env) -> None:
    # Alone, the explanation's "[label`x]" defines nothing and its code stays code; in the
    # comment, the summary's definition makes it a reference that takes the backtick.
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NOT_REPRODUCED,
        commands=(),
        summary=f"[label`x]: {IN_REPO}",
        explanation=f"Read [look][label`x] {IMAGE} | demo` tail.",
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert_no_media_or_outside_links(body)


def test_a_no_break_space_cannot_hide_a_definition_from_the_cleaning(env: Env) -> None:
    # GitHub reads "\u00a0[x]: …" as text; it must not become a definition once trimmed.
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NOT_REPRODUCED,
        commands=(),
        summary="\u00a0[x]: //outside.example/path\n\n[x]",
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert_no_media_or_outside_links(body)


@pytest.mark.parametrize(
    "explanation",
    [
        f"[x]({IN_REPO}/&#46;&#46;/&#46;&#46;/torvalds/linux)",
        f"[x]({IN_REPO}/\\.\\./\\.\\./torvalds/linux)",
        f"See <{IN_REPO}/&#46;&#46;/&#46;&#46;/torvalds/linux> now.",
        f"See [x].\n\n[x]: {IN_REPO}/&#46;&#46;/&#46;&#46;/torvalds/linux",
        f"![p][ref\\]id]\n\n[ref\\]id]: {IN_REPO}/raw/main/p.png",
        f"See [a].\n\n[a]: ><{IN_REPO}>",
        f"See {IN_REPO}\u00a0https://evil.example/p now.",
        f"See {IN_REPO}>www.evil.example now.",
        f"See {IN_REPO}\u3000https://evil.example/p now.",
        f"See [a]({IN_REPO})https://evil.example/p now.",
    ],
    ids=[
        "entity-destination",
        "escaped-destination",
        "entity-autolink",
        "entity-definition",
        "escaped-label-image",
        "angle-quirk-definition",
        "glued-no-break-space",
        "glued-angle",
        "glued-ideographic-space",
        "glued-after-link",
    ],
)
def test_links_cannot_leave_the_repository(env: Env, explanation: str) -> None:
    """Destinations judged as GitHub reads them: entities and backslash escapes decoded,
    labels with escaped brackets, a bare URL running as far as GitHub links it."""
    assert_no_media_or_outside_links(explained(env, explanation))


def test_an_image_cannot_use_a_definition_in_another_field(env: Env) -> None:
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NOT_REPRODUCED,
        commands=(),
        summary=f"[r]: {IN_REPO}/raw/main/p.png",
        explanation="Look at ![p][r] and ![r].",
    )
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(classification_verdict())),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert_no_media_or_outside_links(body)


def hrefs(markdown: str) -> list[str]:
    return re.findall(r'\bhref="([^"]*)"', shown_by_github(markdown))


def test_a_cut_leaves_no_partial_link() -> None:
    texts = [
        f"see {IN_REPO}/blob/main/docs/guide.md now",
        f"see [guide]({IN_REPO}/blob/main/docs/guide.md) now",
        f"see <{IN_REPO}/issues/3> now",
        f"see www.github.com/{TARGET}/issues/3 now",
        f"`x`{IN_REPO}/issues/3 now",
    ]
    for text in texts:
        [whole] = hrefs(sanitize(text, reporter="alice", repo=TARGET, limit=len(text)))
        for limit in range(3, len(text) + 2):
            out = sanitize(text, reporter="alice", repo=TARGET, limit=limit)
            assert len(out) <= limit, (text, limit, out)
            assert set(hrefs(out)) <= {whole}, (text, limit, out)


def test_the_input_cap_leaves_no_partial_link() -> None:
    # Only the first 4 * limit characters are read; the comment takes most of them, so the
    # URL is cut by the cap while the cleaned text is short enough not to be cut again.
    text = "<!--" + "x" * 150 + f"-->{IN_REPO}/issues/123"

    out = sanitize(text, reporter="alice", repo=TARGET, limit=50)

    assert len(out) <= 50
    assert set(hrefs(out)) <= {f"{IN_REPO}/issues/123"}


def test_the_input_cap_keeps_code_whole() -> None:
    # The cap (4 * limit characters) falls right after inline code holding a URL: the code
    # is kept as written.
    code = f"`fetch {IN_REPO}/`."
    text = "<!--" + "x" * (200 - len(code) - 8) + "-->\n" + code + " more prose" * 10

    out = sanitize(text, reporter="alice", repo=TARGET, limit=50)
    shown = render._read(out)

    assert text[:200].endswith(code)
    assert shown is not None
    assert shown[1] == [(False, f"fetch {IN_REPO}/")]


def test_what_the_cleaning_misses_still_shows_no_outside_link(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Were a cleaning step to miss a construct, the check of the result as GitHub reads it
    # still keeps the link out of the comment.
    monkeypatch.setattr(render, "_inline_links", lambda text, keep: text)

    text = "Read [docs](//evil.example/) `a`."
    out = sanitize(text, reporter="alice", repo=TARGET, limit=99)
    body = explained(env, text)

    assert_no_media_or_outside_links(out)
    assert_no_media_or_outside_links(body)
    assert "**Details:**" in body


@pytest.mark.parametrize(
    "explanation",
    [
        # Outside a list item, lines indented less than the fence stay in it.
        "Example:\n\n  ~~~\nFoo<B>\n  ~~~",
        # In a block quote, a line indented less than the item's content ends the fence.
        "> - Run:\n>   ~~~\n>   Foo<B>\n> - Done.",
        # "- - -" is a thematic break, not a list item.
        "- - -\n  ~~~\nFoo<B>\n  ~~~",
    ],
)
def test_code_is_shown_as_written_or_not_at_all(env: Env, explanation: str) -> None:
    written = render._read(explanation)
    shown = render._read(details(explained(env, explanation)))

    assert written is not None
    assert shown is not None
    assert shown[1] in (written[1], [])


def test_cut_code_shows_a_start_of_its_text(env: Env) -> None:
    # GitHub drops the spaces at both ends of " a bc "; a cut keeps showing a start of it.
    body = details(explained(env, "A ` then `` a bc ``", explanation_limit=19))
    shown = render._read(body)

    assert len(body) <= 19
    assert shown is not None
    assert [(block, "a bc".startswith(code)) for block, code in shown[1]] == [(False, True)]


@pytest.mark.parametrize(
    "summary",
    [
        "~~~\n" + "a" * 50 + "\n~~~",
        # "2." cannot interrupt a paragraph: no code here, but a fence written anew would be.
        "Intro\n2. ~~~\n   " + "a" * 50,
        'Intro\n2. ~~~\n   <?xml version="1.0"',
    ],
)
def test_text_cleaned_whole_writes_no_code_that_takes_the_rest(env: Env, summary: str) -> None:
    # The table's code makes the comment fall back to cleaning every field whole; nothing
    # in the summary, cut or not, may hold Details.
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NOT_REPRODUCED, commands=(), summary=summary
    )
    table = classification_verdict(explanation="| a |\n|---|\n| `<b>x</b>|y` |")
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(table)),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
        explanation_limit=40,
    )

    assert "<p><strong>Details:</strong></p>" in shown_by_github(body)
    assert "<b>" not in body


def test_text_cleaned_whole_keeps_a_reference_defined_in_another_field(env: Env) -> None:
    # The definition's label holds code GitHub does not show, so every field is cleaned
    # whole; the label must still read the same in both fields.
    verdict = reproduction_verdict(
        outcome=ReproductionOutcome.NOT_REPRODUCED,
        commands=(),
        summary=f"[API `init`]: {IN_REPO}",
    )
    explanation = classification_verdict(explanation="Read [guide][API `init`] and ``v`1``.")
    body = posted_comment(
        env,
        [
            (Phase.CLASSIFICATION, succeeded(explanation)),
            (Phase.REPRODUCTION, succeeded(verdict)),
        ],
    )

    assert f'<a href="{IN_REPO}">guide</a>' in shown_by_github(body)


def test_a_code_element_of_the_prose_cannot_stand_in_for_kept_code() -> None:
    # The first span (over three lines) is prose, yet GitHub reads it as code with the
    # same text as the kept span, whose opening delimiter the tag attribute takes.
    payload = 'x"> ![p][ref\\]id]'
    rest = f"\n\n[ref\\]id]: {IN_REPO}/raw/main/p.png"
    text = f'`\n{payload}\n`\n\nRead <span title="``{payload}`` tail.{rest}'
    twin = f'`\n{payload}\n`\n\nRead <span title="``\ue0000\ue001`` tail.{rest}'

    assert not render._renders_as_twin(text, twin, {"\ue0000\ue001": (False, payload)})


def test_cutting_never_leaves_code_open() -> None:
    def cut(text: str, limit: int) -> str:
        return sanitize(text, reporter="alice", repo="example/widgets", limit=limit)

    block = cut("```\n" + "a\n" * 50 + "```", 30)

    assert cut("`" + "a" * 50 + "` tail", 20) == "`" + "a" * 17 + "`…"
    assert cut("``a`b`` tail", 7) == "``a``…"
    assert cut("See o/r#12345.", 11) == "See `o/r#`…"
    assert len(block) <= 30
    assert block.startswith("```\na\n")
    assert block.endswith("\n```\n…")


def test_text_cleaned_whole_is_cut_outside_references(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "_renders_as_twin", lambda *_: False)

    out = sanitize("See `<b>x</b>` o/r#12345.", reporter="alice", repo="example/widgets", limit=17)

    assert out == "See \\`x\\` ``o/``…"


@pytest.mark.parametrize(
    "text",
    [
        "@" * 20000 + " ",
        "&#64;" * 20000 + " ",
        "](x) " * 8000,
        ("\\" * 50 + "](x)") * 4000,
        "[" * 50000 + "](x)",
        "](" * 50000,
        "![" * 50000,
        '<a href="//e">' * 20000,
        "<<!---->!---->" * 5000,
        "> " * 50000 + "[x]",
        "<http:" * 50000,
        "<bob@" * 50000,
        "[a](https://github.com/example/widgets/" * 20000,
        "` " * 50000,
        "`<a href=x>` " * 20000,
        "```\n" * 30000,
        "\\`" * 50000,
        "x" + "`" * 1599 + " " + "`a` " * 1599,
        "https://github.com/example/widgets>" * 20000,
        "https://" * 100000,
        "https://github.com/example/widgets/" + "_www.x" * 100000,
        "xhttps://github.com/example/widgets>" * 20000,
        " " * 3000 + "~~~\n" + "\n" * 5000,
    ],
    ids=[
        "at-run",
        "entity-run",
        "closers",
        "escaped-closers",
        "openers",
        "unclosed-destinations",
        "image-openers",
        "unclosed-html-links",
        "nested-comments",
        "deep-quote",
        "scheme-openers",
        "email-openers",
        "kept-unclosed-links",
        "code-spans",
        "code-spans-with-tags",
        "fences",
        "escaped-backticks",
        "wide-delimiters",
        "angle-separated-urls",
        "dense-url-starts",
        "inner-www-starts",
        "letter-glued-urls",
        "indented-fence-rows",
    ],
)
def test_sanitizing_hostile_input_stays_fast(text: str) -> None:
    """Worst cases of the review, and more of the same kind: the time sanitizing takes
    must not grow with the square of the input (each one took seconds to minutes). A
    timer fails a slow case after 5 s instead of waiting for it to finish."""

    def too_slow(signum: int, frame: object) -> None:
        pytest.fail("sanitizing took longer than 5 s")

    previous = signal.signal(signal.SIGALRM, too_slow)
    signal.setitimer(signal.ITIMER_REAL, 5)
    try:
        for limit in (2000, 200_000):
            out = sanitize(text, reporter="alice", repo="example/widgets", limit=limit)
            assert len(out) <= limit
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_markup_that_does_not_settle_loses_every_markup_character(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(render, "_MAX_PASSES", 1)

    out = sanitize(
        "see [docs](https://evil.example/) [@](x)bob &#64;carol ![x](y) <a href=x>z",
        reporter="alice",
        repo="example/widgets",
        limit=2000,
    )

    assert not set(out) & set("[]()<>!@&")
    assert "evil" not in out


def test_explanation_is_cut_at_2000_characters_by_default(env: Env) -> None:
    text = details(explained(env, "x" * 3000))

    assert len(text) == 2000
    assert text == "x" * 1999 + "…"


def test_explanation_limit_is_configurable(env: Env) -> None:
    text = details(explained(env, "word " * 100, explanation_limit=50))

    assert len(text) <= 50
    assert text.endswith("…")
