"""Issue comment rendering: a fixed template skeleton plus the agent's explanation.

``render_comment`` turns a report (the structured content of one comment) into Markdown.
The skeleton headings come in Chinese and English; any other language gets the English
headings. Agent-written text is cleaned by ``sanitize`` before it is placed in the
comment: it may @-mention only the Reporter, carries no images, links only within the
target repository, and is cut to the configured length.

Report keys (all optional except where a kind needs them):

- ``kind``: ``classification``, ``duplicate``, ``reproduction``, ``platform_unavailable``,
  ``needs_info`` or ``stopped``; any other kind (e.g. ``follow_up``) renders only the
  generic parts.
- ``primary``, ``priority``: the Classification; the priority is shown for bugs.
- ``duplicate_of`` (issue number, ``0`` = none), ``fixed_in``: what the issue duplicates
  or what already fixed it.
- ``closes``: the run closes the issue (a duplicate). The note under a duplicate then says
  a reply reopens the issue; without it the note only asks what differs.
- ``reproduction``: ``outcome``, ``audit``, ``summary``, ``commands``
  (``command``/``exit_code``/``output_excerpt``). With ``audit`` ``failed`` the comment
  says the run was not confirmed and shows none of the summary, commands or
  ``reproduction_explanation``: nothing of the agent's unconfirmed account.
- ``platform_unavailable``: ``required_platforms``, ``static_findings``, ``code_refs``
  (each shown as code, cut to its path and line or symbol).
- ``needs_info``: ``missing_info``.
- ``stopped``: ``stop`` (``intended_design`` or ``not_an_issue``) and ``stop_quote``, the
  Maintainer's words the stop rests on, quoted so the Maintainer can correct a misreading.
- ``explanation``, ``reproduction_explanation``: the agent's paragraphs for the Reporter.
"""

from __future__ import annotations

import bisect
import heapq
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import unescape
from typing import Any

import cmarkgfm
from cmarkgfm.cmark import Options

from kibitzbot.drafts import code_span, fenced

DEFAULT_EXPLANATION_LIMIT = 2000
"""Characters of agent-written text kept per comment section."""


@dataclass(frozen=True, slots=True)
class CommentStyle:
    language: str
    """Reply language; pick it with ``reply_language``."""
    reporter: str
    """Login of the Reporter, the only account the comment may @-mention."""
    repo: str
    """Target repository (``owner/name``); links may only point into it."""
    explanation_limit: int = DEFAULT_EXPLANATION_LIMIT


def reply_language(profile_language: str | None, source_language: str) -> str:
    """The comment language: the profile's forced language, else ``source_language``.

    ``source_language`` is the Classification Verdict's ``reply_language`` for a triage
    comment, or ``detect_language`` of the latest human comment for a Follow-up reply.
    """
    return profile_language or source_language


_SCRIPTS = (
    ("ja", re.compile(r"[\u3040-\u30ff]")),
    ("ko", re.compile(r"[\uac00-\ud7af]")),
    ("zh", re.compile(r"[\u4e00-\u9fff]")),
    ("ru", re.compile(r"[\u0400-\u04ff]")),
)


def detect_language(text: str) -> str:
    """A language code for ``text`` judged by its script; ``en`` for Latin script or none.

    Only the script is reliable without a model: languages written in Latin script all
    come out as ``en``, and so get the English headings they would get anyway.
    """
    for code, script in _SCRIPTS:
        if len(script.findall(text)) >= 2:
            return code
    return "en"


@dataclass(frozen=True, slots=True)
class _Headings:
    title: str
    classification: str
    priority: str
    duplicate_of: str
    duplicate_note: str
    duplicate_note_closed: str
    fixed_in: str
    reproduction: str
    reproduced: str
    not_reproduced: str
    unconfirmed: str
    commands: str
    exit_code: str
    platform_unavailable: str
    required_platform: str
    static_findings: str
    code_refs: str
    missing_info: str
    details: str
    stopped_intended: str
    stopped_not_an_issue: str
    stop_quote: str


_ENGLISH = _Headings(
    title="kibitzbot triage",
    classification="Classification",
    priority="Priority",
    duplicate_of="Duplicate of",
    duplicate_note="If this is not a duplicate, reply with what differs.",
    duplicate_note_closed=(
        "If this is not a duplicate, reply with what differs and the issue will be reopened"
        " for another look."
    ),
    fixed_in="Fixed in",
    reproduction="Reproduction",
    reproduced="reproduced",
    not_reproduced="not reproduced",
    unconfirmed="The execution record did not confirm the claimed reproduction.",
    commands="Commands to rerun",
    exit_code="exit code",
    platform_unavailable="not possible on the available platforms",
    required_platform="Required platform",
    static_findings="Static analysis",
    code_refs="Code references",
    missing_info="Information needed",
    details="Details",
    stopped_intended=(
        "A Maintainer said this behavior is intended. kibitzbot stops working on this issue."
    ),
    stopped_not_an_issue=(
        "A Maintainer said this is not an issue. kibitzbot stops working on this issue."
    ),
    stop_quote="Based on these words from the Maintainer's comment",
)

_CHINESE = _Headings(
    title="kibitzbot 分诊结果",
    classification="分类",
    priority="优先级",
    duplicate_of="重复于",
    duplicate_note="如果这不是重复问题，请回复说明区别。",
    duplicate_note_closed="如果这不是重复问题，请回复说明区别，issue 会重新打开并重新分诊。",
    fixed_in="已修复于",
    reproduction="复现",
    reproduced="已复现",
    not_reproduced="未复现",
    unconfirmed="执行记录未能证实所述的复现结果。",
    commands="可重跑的命令",
    exit_code="退出码",
    platform_unavailable="当前平台无法复现",
    required_platform="所需平台",
    static_findings="静态检查",
    code_refs="相关代码",
    missing_info="需要补充的信息",
    details="说明",
    stopped_intended="维护者表示这是有意的设计。kibitzbot 不再处理此 issue。",
    stopped_not_an_issue="维护者表示这不是问题。kibitzbot 不再处理此 issue。",
    stop_quote="依据维护者评论中的原话",
)

_CHINESE_NAMES = ("chinese", "中文", "汉语", "漢語", "简体", "繁體", "繁体")


def _headings(language: str) -> _Headings:
    name = language.strip().casefold()
    if name.startswith("zh") or any(n in name for n in _CHINESE_NAMES):
        return _CHINESE
    return _ENGLISH


# Sanitizing ---------------------------------------------------------------------------

_INPUT_FACTOR = 4
"""``sanitize`` reads at most ``limit`` times this many characters of its input. Cleaning
only removes text, and ordinary text loses far less than three quarters of itself (a link
outside the repository keeps its text); past this point nothing could still reach the
``limit`` characters shown, while every step stays bounded by the input it gets."""
_MAX_PASSES = 16
"""Rounds of cleaning before ``sanitize`` gives up on the markup. Ordinary text settles in
two or three; only constructs nested to join anew after each removal take more."""

_UNESCAPED = r"(?<!\\)((?:\\\\)*)"
"""Opens an image pattern: its ``!`` is not backslash-escaped (``\\![x]`` is a literal
``!`` before a link); group 1 keeps the escaped backslashes before it."""
_LABEL_TEXT = r"(?:[^\\\[\]]|\\[\s\S]){1,999}"
"""A link label's text: brackets in it only backslash-escaped (``[ref\\]id]``), at most
999 of its characters (GFM 0.29-gfm, 4.7), which also bounds every match attempt."""
_LABEL = rf"\[({_LABEL_TEXT})\]"
_MD_IMAGE_REFERENCE = re.compile(
    _UNESCAPED + r"!\[((?:[^\\\]]|\\[\s\S]){0,999})\]\[((?:[^\\\[\]]|\\[\s\S]){0,999})\]"
)
"""``![alt][label]`` and ``![label][]``."""
_MD_IMAGE_SHORTCUT = re.compile(_UNESCAPED + r"!" + _LABEL + r"(?![\[(])")
"""``![label]``."""
_CONTAINERS = r"(?:[ \t]*(?:>|(?:[-+*]|\d{1,9}[.)])[ \t]))*[ \t]*"
"""The markers of the block quotes and list items holding a line (``> - ``)."""
_DEFINITION_LINE = re.compile(rf"^{_CONTAINERS}{_LABEL}:[^\n]*\n?", re.MULTILINE)
"""A link reference definition line with its container markers: a definition in a
container block defines its label for the whole document (GFM 0.29-gfm, 4.7, example
187)."""
_LINK_DEFINITION = re.compile(
    rf"^{_CONTAINERS}\[{_LABEL_TEXT}\]:[ \t]*(<[^<>\n]*>|\S*)[^\n]*", re.MULTILINE
)
"""The same line, with the definition's destination."""
_BRACKETED = re.compile(_LABEL)
_HTML_COMMENT = re.compile(r"<!--(?:.*?-->|.*)", re.DOTALL)
"""An HTML comment; one never closed runs to the end of the text."""
_HTML_ELEMENT_NAMES = """
    a abbr address area article aside audio b base bdi bdo blockquote body br button
    canvas caption cite code col colgroup data datalist dd del details dfn dialog div dl
    dt em embed fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 head header
    hgroup hr html i iframe img input ins kbd label legend li link main map mark math menu
    meta meter nav noscript object ol optgroup option output p picture pre progress q rp
    rt ruby s samp script search section select slot small source span strong style sub
    summary sup svg table tbody td template textarea tfoot th thead time title tr track u
    ul var video wbr
    acronym applet basefont bgsound big blink center dir font frame frameset image
    isindex keygen listing marquee menuitem multicol nextid nobr noembed noframes param
    plaintext rb rtc spacer strike tt xmp
"""
"""Names the HTML parser makes elements of: the WHATWG HTML Standard's element index
(https://html.spec.whatwg.org/multipage/indices.html#elements-3; ``svg`` and ``math``
open SVG and MathML), then the obsolete elements it still parses (section 16, "Obsolete
features"), ``image`` included, which the parser turns into ``<img>``. Any other name
makes an unknown element, which can neither link nor show media."""
_HTML_ELEMENTS = frozenset(_HTML_ELEMENT_NAMES.split())
_HTML_TAG = re.compile(
    rf"</?(?:{'|'.join(sorted(_HTML_ELEMENTS))})(?=[\t\n\f\r />])", re.IGNORECASE
)
"""Start of an opening or closing tag of an element in ``_HTML_ELEMENTS``: the name ends at
whitespace, ``/`` or ``>`` as the parser reads it (``Vec<u8>`` names no ``u``)."""
_DESTINATION = re.compile(r"\s*(?:<([^<>\n]*)>|(\S*))")
"""The URL opening an inline link's ``(...)`` part, before any title."""
_BRACKET = re.compile(r"[\[\]]")
_AUTOLINK = re.compile(r"<((?:[A-Za-z][A-Za-z0-9+.-]{1,31}:|www\.)[^<>\x00-\x20]*)>", re.IGNORECASE)
"""An autolink of any scheme (CommonMark 0.29, 6.5), and ``<www....>``."""
_EMAIL_AUTOLINK = re.compile(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>")
"""An email autolink (CommonMark 0.29, 6.5), with a looser domain."""
_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s<>]+", re.IGNORECASE)
"""A bare URL as the cleaning finds it; GitHub may link more of the text after it (see
``_RUN_END``)."""
_RUN_END = re.compile(r"[ \t\n\r<]")
"""Where a link GitHub makes of a bare URL ends at the latest: a space, tab, line break or
``<``. Whatever comes before is in its run (``>``, a no-break space, a backtick, even inline
code); trailing punctuation can only make the link shorter."""
_URL_START = re.compile(r"https?://|www\.", re.IGNORECASE)
_INNER_URL_START = re.compile(r"(?<![A-Za-z])https?://|(?<=[\s>*_~(])www\.", re.IGNORECASE)
"""Where GitHub can start a link of its own inside a run, once something before ends the
text (a link's ``)``, inline code): a scheme not after a letter, ``www.`` after whitespace,
``>``, ``*``, ``_``, ``~`` or ``(``. A ``www.`` inside a path (``docs/www.md``) is not one."""
_URL_BREAK = re.compile(r"[\s<>]")
"""Where the text of a bare URL ends (``_BARE_URL``)."""
_MAX_URL_STARTS = 8
"""URL starts one run may hold before every URL in it is dropped. Each start is judged
against the rest of the run, so the bound keeps the work linear; written text has one or
two in a run."""
_ESCAPED_PUNCTUATION = re.compile(r"\\([!-/:-@\[-`{-~])")
"""A backslash escape, which GitHub reads as the character alone (CommonMark 0.31, 2.4)."""
_LINK_OR_IMAGE = re.compile(r'<a href="([^"]*)"|<img ')
"""A link (its escaped destination) or an image in cmark-gfm's HTML."""
_MENTION = re.compile(
    r"(?:@|&#0*64;|&#[xX]0*40;|&commat;)++([A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9_.-]+)?)?"
)
"""A run of ``@`` (also written as HTML entities) and the login or team after it, if any:
the run is taken whole (possessively), so a run is scanned once whatever follows it, and
removing it leaves no ``@`` before the name."""
_MARKUP = str.maketrans("", "", "[]()<>!@&")
"""What ``sanitize`` removes when the markup does not settle: no link, image, HTML,
entity or mention can be written without these characters."""
_CROSS_REFERENCE = re.compile(r"(?<![\w./-])([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)#(\d+)")
_URL_HOST = re.compile(r"^(?:https?://)?(?:www\.)?", re.IGNORECASE)
_ENCODED_SEPARATOR = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
_CODE_REF = re.compile(r"[^\s:#()`]+(?::\d+(?:[-:]\d+)*|[:#][^\W\d][\w.:]*)?")
"""A code ref as shown: the path, then a line (``:12``, ``:12-20``) or a symbol
(``:lookup``, ``#L12``, ``:Parser::next``); the path is what the static evidence audit
checks."""
_SLOT_CHARS = re.compile("[\ue000\ue001]")
"""The private-use characters that delimit a code slot; removed from the input first."""
_SLOT = re.compile("\ue000(\\d{1,9})\ue001")
"""Where a code segment stands while the prose around it is cleaned."""
_LINE_ENDING = re.compile(r"\r\n?")
"""A line ending other than a line feed; GitHub reads a lone carriage return as one too."""
_FENCE_OPEN = re.compile(
    r"((?:[ ]{0,3}>[ ]?+)*+)((?:[ ]{0,3}(?:[-+*]|\d{1,9}[.)])[ ]++)*+[ ]*+)(`{3,}|~{3,})(.*)"
)
"""A fenced code block's opening line: block quote markers, then list item markers and
indentation, then the fence and its info string. A marker takes the spaces after it
(CommonMark 0.31, 5.1 and 5.2), so nothing is read two ways."""
_QUOTE_MARKER = r"[ ]{0,3}>[ ]?+"
_INFO = re.compile(r"[\w+#.-]{1,32}")
"""An info string (language name) kept on a fenced block written anew."""
_TICKS = re.compile(r"`+")
_CODE_DELIMITER = re.compile(_UNESCAPED + r"(`|~{3,})")
"""A backtick, or a run of tildes that could open a fenced block, not escaped already."""
_HTML_BLOCK_START = re.compile(rf"^({_CONTAINERS})<(?=[A-Za-z/!?])", re.MULTILINE)
"""A ``<`` opening a line (inside its container blocks) the way an HTML block starts."""
_RENDERED_CODE = re.compile(
    r"(<pre[^>]*><code[^>]*>)(.*?)</code></pre>|<code>(.*?)</code>", re.DOTALL
)
"""A code element of cmark-gfm's HTML (which leaves raw HTML out): a block (its opening
tags, its text) or inline code (its text), the text escaped."""


@dataclass(frozen=True, slots=True)
class _Code:
    """A code segment of agent-written text, posted as code whatever it holds."""

    text: str
    info: str | None
    """A fenced block's info string (``""`` for none); ``None`` for inline code."""
    opener: str = ""
    """What opens a fenced block's first line: its block quote and list item markers and
    its indentation."""
    lead: str = ""
    """What opens each later line: the same, with list item markers written as spaces."""


def sanitize(text: str, *, reporter: str, repo: str, limit: int, one_line: bool = False) -> str:
    """Agent-written ``text`` made safe to post on ``repo``; with ``one_line``, its words
    joined on one line.

    Code is kept as written: inline code on one line and fenced code blocks (in block
    quotes and list items too; none with ``one_line``) are set apart, the rest is cleaned,
    and the code is put back between delimiters longer than any backtick run of the
    result. GitHub's parser (cmark-gfm) must read ``text`` as holding exactly the code set
    apart, and the result as it reads its twin, where each code's content is a token (see
    ``_renders_as_twin``). Otherwise the whole text is cleaned instead, its code as prose.
    So code shows as code, as written, and nothing outside code escapes the cleaning.
    ``render_comment`` checks its whole comment the same way.

    The cleaning drops HTML comments, closed or not, and the tags of every HTML element
    (links, images, media, frames, SVG and MathML among them), keeping the text between
    them; drops images (inline, and reference-style with the definitions only they used)
    and escapes the ``!`` of an image reference with no definition in ``text`` (one in
    another field of the comment could make it an image); keeps the text of links
    pointing outside ``repo`` and drops the link, judging each link by its destination as
    GitHub reads it (HTML entities and backslash escapes decoded) whatever its text holds
    (paired brackets included) and wherever its definition stands (block quotes, list
    items); keeps no link whose parentheses hold brackets past its destination; drops
    autolinks of any scheme outside ``repo``, email autolinks, and bare URLs outside
    ``repo``, each judged as far as GitHub would link it (``_bare_urls``); removes ``@``
    from every mention except the Reporter's, wherever it stands and however it is
    written; turns references to other repositories (``owner/name#12``) into code;
    escapes a ``<`` opening a line, so no HTML block starts (one could hold the rest of the
    comment, template and code included, as raw HTML), and every backtick and the first of
    three or more tildes in a row, so the prose writes no code (a cut one could hold the
    rest of the comment). Then cuts to ``limit`` characters, never inside code it keeps or
    writes, nor inside or right after a URL GitHub would link with the ``…``.

    Removing one construct can join the text around it into another (``[@](x)bob``), so
    the steps repeat until none changes the text. Only the first ``limit`` times
    ``_INPUT_FACTOR`` characters are read, and every step takes time linear in its input;
    prose still changing after ``_MAX_PASSES`` rounds loses every character markup needs.

    Last, GitHub's parser must read the result as showing no image and linking only into
    ``repo`` (``_links_only_inside``); otherwise the whole text is cleaned, and failing
    that, cleaned with every character markup needs and every bare URL removed.
    """
    tokens: dict[str, tuple[bool, str]] = {}
    kept = _keep_code(
        text, reporter=reporter, repo=repo, limit=limit, one_line=one_line, tokens=tokens
    )
    if kept and _renders_as_twin(*kept, tokens) and _links_only_inside(kept[0], repo):
        return kept[0]
    whole = _clean_all(text, reporter=reporter, repo=repo, limit=limit, one_line=one_line)
    if _links_only_inside(whole, repo):
        return whole
    return _clean_all(text, reporter=reporter, repo=repo, limit=limit, one_line=one_line, bare=True)


def _keep_code(
    text: str,
    *,
    reporter: str,
    repo: str,
    limit: int,
    one_line: bool,
    tokens: dict[str, tuple[bool, str]],
) -> tuple[str, str] | None:
    """``text`` cleaned around its code, which is kept, and its twin (see ``_assemble``);
    ``None`` when GitHub's parser does not read ``text`` as holding exactly that code."""
    prepared = _prepared(text, limit, one_line)
    prose, codes = _protect_code(prepared, fences=not one_line)
    if not _holds(prepared, codes):
        return None
    if _capped(text, limit):
        prose = prose[: _url_free_end(prose)]
    return _finish(prose, codes, reporter=reporter, repo=repo, limit=limit, tokens=tokens)


def _holds(markdown: str, codes: list[_Code]) -> bool:
    """Whether GitHub's parser reads ``markdown`` as holding ``codes`` and no other code, in
    order, each as it is written anew (``_read_back``; a block of no line as one of an
    empty line)."""
    read = _read(markdown)
    return read is not None and [
        (block, content or "\n" if block else content) for block, content in read[1]
    ] == [_read_back(code, code.text) for code in codes]


def _clean_all(
    text: str, *, reporter: str, repo: str, limit: int, one_line: bool, bare: bool = False
) -> str:
    """``text`` cleaned whole, its code as prose: shown with its delimiters, not as code;
    with ``bare``, also without any character markup needs (see ``_without_markup``)."""
    prepared = _prepared(text, limit, one_line)
    if _capped(text, limit):
        prepared = prepared[: _url_free_end(prepared)]
    return _finish(prepared, [], reporter=reporter, repo=repo, limit=limit, tokens={}, bare=bare)[0]


def _prepared(text: str, limit: int, one_line: bool) -> str:
    """What ``sanitize`` reads of ``text``: its start, line endings as line feeds, without
    the characters slots are made of; with ``one_line``, its words joined by spaces."""
    text = _SLOT_CHARS.sub("", _LINE_ENDING.sub("\n", text[: limit * _INPUT_FACTOR]))
    return " ".join(text.split()) if one_line else text


def _capped(text: str, limit: int) -> bool:
    """Whether ``sanitize`` reads only a start of ``text``. The prose it reads then must not
    end in a URL (``_url_free_end``): one the cut shortens links elsewhere (``…/issues/123``
    cut to ``…/issues/1``). Code set apart first keeps the URLs it holds."""
    return len(text) > limit * _INPUT_FACTOR


def _url_free_end(text: str, start: int = 0) -> int:
    """Where ``text`` ends without the URL (starting at ``start`` or later) that runs into its
    end, if any: cut text must not end in one, since what is left of it, or a "…" written
    after it, would make GitHub link somewhere else."""
    begin = max(start, *(text.rfind(char) + 1 for char in " \t\n\r<"))
    url = _URL_START.search(text, begin)
    return url.start() if url else len(text)


def _finish(
    prose: str,
    codes: list[_Code],
    *,
    reporter: str,
    repo: str,
    limit: int,
    tokens: dict[str, tuple[bool, str]],
    bare: bool = False,
) -> tuple[str, str]:
    """``prose`` cleaned (with ``bare``, without markup at all), its code delimiters
    escaped, with references to other repositories as code, and put together with
    ``codes`` (see ``_assemble``)."""

    def keep(url: str) -> bool:
        return _in_repo(url, repo)

    def protect(reference: str) -> str:
        codes.append(_Code(reference, None))
        return f"\ue000{len(codes) - 1}\ue001"

    prose = _clean_markup(prose, reporter=reporter, repo=repo, keep=keep, code=protect, bare=bare)
    prose = _escape_html_block_starts(_CODE_DELIMITER.sub(r"\1\\\2", prose), keep)
    # Markdown whitespace only: a no-break space is text to GitHub, and stripping it could
    # turn what the cleaning saw as text into a definition or an HTML block.
    return _assemble(prose.strip(" \t\n"), codes, limit, tokens)


def _clean_markup(
    text: str,
    *,
    reporter: str,
    repo: str,
    keep: Callable[[str], bool],
    code: Callable[[str], str],
    bare: bool = False,
) -> str:
    """The prose steps of ``sanitize``, up to the references to other repositories, which
    ``code`` writes as code; with ``bare``, ``_without_markup`` instead of the rounds."""

    def mention(match: re.Match[str]) -> str:
        name = match.group(1)
        if name is None or name.casefold() == reporter.casefold():
            return match.group(0)
        return name

    for _ in range(0 if bare else _MAX_PASSES):
        cleaned = _HTML_COMMENT.sub("", text)
        cleaned = _inline_links(cleaned, keep)
        cleaned = _drop_image_references(cleaned)
        cleaned = _html_tags(cleaned)
        cleaned = _LINK_DEFINITION.sub(
            lambda m: m.group(0) if keep(_destination(m[1])) else "", cleaned
        )
        cleaned = _AUTOLINK.sub(lambda m: m.group(0) if keep(m[1]) else "", cleaned)
        cleaned = _EMAIL_AUTOLINK.sub("", cleaned)
        cleaned = _bare_urls(cleaned, keep)
        cleaned = _MENTION.sub(mention, cleaned)
        if cleaned == text:
            break
        text = cleaned
    else:
        text = _without_markup(text)
    return _CROSS_REFERENCE.sub(
        lambda m: m.group(0) if m.group(1).casefold() == repo.casefold() else code(m[0]),
        text,
    )


def _without_markup(text: str) -> str:
    """``text`` without ``[``, ``]``, ``(``, ``)``, ``<``, ``>``, ``!``, ``@`` and ``&``,
    then without bare URLs: no link, image, HTML, entity or mention is left to write."""
    return _BARE_URL.sub("", text.translate(_MARKUP))


def _bare_urls(text: str, keep: Callable[[str], bool]) -> str:
    """``text`` without the bare URLs ``keep`` refuses, each judged as far as GitHub may
    link it. A run (up to ``_RUN_END``) that holds a bare URL is split where GitHub can
    begin a link: at each bare URL and each ``_INNER_URL_START`` (after a link's ``)``,
    say). Each part keeps its URL only if both readings stay in the repository, the link
    running to the end of the run and the link ending where the next part begins, and
    neither holds a backtick or ``~~~`` (escaping them later would put a backslash in the
    link). A refused part loses its URL text, up to whitespace, ``<`` or ``>``.

    A run with more than ``_MAX_URL_STARTS`` starts loses every URL in it, and positions
    are read with cursors that only move forward, so the work stays linear in ``text``."""
    ends = [match.start() for match in _RUN_END.finditer(text)]
    breaks = [match.start() for match in _URL_BREAK.finditer(text)]
    inner = [match.start() for match in _INNER_URL_START.finditer(text)]
    firsts = [match.start() for match in _BARE_URL.finditer(text)]

    def cursor(positions: list[int]) -> Callable[[int], int]:
        """The first of ``positions`` at or after its argument, which must not decrease
        from call to call; the end of ``text`` when there is none."""
        at = 0

        def following(start: int) -> int:
            nonlocal at
            while at < len(positions) and positions[at] < start:
                at += 1
            return positions[at] if at < len(positions) else len(text)

        return following

    def kept(link: str) -> bool:
        return keep(link) and "`" not in link and "~~~" not in link

    run_end = cursor(ends)
    url_break = cursor(breaks)
    out: list[str] = []
    done = 0
    index = 0
    inside = 0
    while index < len(firsts):
        first = firsts[index]
        end = run_end(first)
        run = index
        while index < len(firsts) and firsts[index] < end:
            index += 1
        while inside < len(inner) and inner[inside] <= first:
            inside += 1
        nested = inside
        while inside < len(inner) and inner[inside] < end:
            inside += 1
        ordered = list(dict.fromkeys(heapq.merge(firsts[run:index], inner[nested:inside])))
        bounded = len(ordered) <= _MAX_URL_STARTS
        for number, start in enumerate(ordered):
            stop = ordered[number + 1] if number + 1 < len(ordered) else end
            url_end = min(stop, url_break(start))
            out.append(text[done:start])
            if bounded and kept(text[start:end]) and kept(text[start:stop]):
                out.append(text[start:url_end])
            done = url_end
    out.append(text[done:])
    return "".join(out)


def _destination(written: str) -> str:
    """A link definition's destination: inside its ``<>`` when written in them."""
    return written[1:-1] if written[:1] == "<" and written[-1:] == ">" else written


def _protect_code(text: str, *, fences: bool) -> tuple[str, list[_Code]]:
    """``text`` with each code segment replaced by a slot, and the segments by number.

    A fenced block runs to its closing fence, to the end of its block quote, to a line
    indented less than the fence (one that ends the list item holding it), or to the end
    of the text; its lines are kept without their markers and indentation. Whether GitHub
    reads it the same way is checked on the result."""
    codes: list[_Code] = []

    def slot(code: _Code) -> str:
        codes.append(code)
        return f"\ue000{len(codes) - 1}\ue001"

    lines = text.split("\n")
    prose: list[str] = []
    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.fullmatch(lines[index]) if fences else None
        if opening and not (opening[3][0] == "`" and "`" in opening[4]):
            quote, indent, fence = opening[1], len(opening[2]), opening[3]
            inside = re.compile(rf"(?:{_QUOTE_MARKER}){{{quote.count('>')}}}")
            closing = re.compile(
                rf" {{0,{indent + 3}}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*"
            )
            body: list[str] = []
            index += 1
            while index < len(lines) and (marked := inside.match(lines[index])):
                line = lines[index][marked.end() :]
                spaces = len(line) - len(line.lstrip(" "))
                if closing.fullmatch(line):
                    index += 1
                    break
                if spaces < indent and line.strip():
                    break
                body.append(line[min(indent, spaces) :])
                index += 1
            words = opening[4].split()
            info = words[0] if words and _INFO.fullmatch(words[0]) else ""
            code = _Code("\n".join(body), info, quote + opening[2], quote + " " * indent)
            prose.append(slot(code))
            continue
        prose.append(_protect_inline_code(lines[index], slot))
        index += 1
    return "\n".join(prose), codes


def _protect_inline_code(line: str, slot: Callable[[_Code], str]) -> str:
    """``line`` with its code spans replaced by slots: a backtick run (its first backtick
    escaped by a backslash does not count) opens one, the next run of the same length
    closes it."""
    runs = [(match.start(), match.end()) for match in _TICKS.finditer(line)]
    if len(runs) < 2:
        return line
    by_length: dict[int, list[int]] = {}
    for number, (start, end) in enumerate(runs):
        by_length.setdefault(end - start, []).append(number)
    parts: list[str] = []
    done = 0
    number = 0
    while number < len(runs):
        start, end = runs[number]
        opener = start + 1 if _escaped(line, start) else start
        later = by_length.get(end - opener, [])
        position = bisect.bisect_right(later, number)
        if opener == end or position == len(later):
            number += 1
            continue
        closer = later[position]
        parts += [line[done:opener], slot(_Code(line[end : runs[closer][0]], None))]
        done = runs[closer][1]
        number = closer + 1
    return "".join(parts) + line[done:]


def _escape_html_block_starts(text: str, keep: Callable[[str], bool]) -> str:
    """``text`` with a backslash before each ``<`` that could start an HTML block, except
    one opening an autolink ``keep`` takes."""

    def escape(match: re.Match[str]) -> str:
        link = _AUTOLINK.match(text, match.end(1))
        if link and keep(link[1]):
            return match.group(0)
        return match.group(1) + "\\<"

    return _HTML_BLOCK_START.sub(escape, text)


def _assemble(
    prose: str, codes: list[_Code], limit: int, tokens: dict[str, tuple[bool, str]]
) -> tuple[str, str]:
    """``prose`` with each slot replaced by its code between delimiters no backtick run of
    the whole can close, cut to ``limit`` characters outside any delimiter; and its twin,
    the same with each code's content a new token, which ``tokens`` maps to what GitHub
    must read in its place (see ``_read_back``). Tokens are made of the characters slots
    are, which no input holds. A slot the cleaning broke loses its code; what is left of it
    becomes U+FFFD, which no markup pattern holds either."""
    longest = max(
        (len(run) for part in (prose, *(c.text for c in codes)) for run in _TICKS.findall(part)),
        default=0,
    )
    ticks = "`" * (longest + 1)
    fence = "`" * max(3, longest + 1)

    def render(code: _Code, text: str) -> str:
        if code.info is None:
            pad = " " if text[:1] == "`" or text[-1:] == "`" else ""
            return f"{ticks}{pad}{text}{pad}{ticks}"
        return code.opener + f"\n{code.lead}".join((fence + code.info, *text.split("\n"), fence))

    def measure(code: _Code, text: str) -> int:
        """``len(render(code, text))``, without writing it: a block's lead opens each of its
        lines after the first."""
        if code.info is None:
            padded = text[:1] == "`" or text[-1:] == "`"
            return 2 * len(ticks) + len(text) + 2 * padded
        rows = text.count("\n") + 3
        return (
            len(code.opener)
            + 2 * len(fence)
            + len(code.info)
            + len(text)
            + 2
            + (rows - 1) * len(code.lead)
        )

    # The pieces in order, each with what joins it to the text before: a backslash or
    # backtick next to an inline code delimiter would change its run. Code is measured,
    # and written out only once it is known to fit, so the work stays linear in the input.
    parts: list[tuple[str, str | _Code]] = []
    size = 0
    done = 0
    tail = ""
    after_inline = False
    used: set[int] = set()
    slots = _SLOT.finditer(prose)
    while size <= limit:
        match = next(slots, None)
        text = _SLOT_CHARS.sub("\ufffd", prose[done : match.start() if match else len(prose)])
        if text:
            lead = " " if after_inline and text[0] == "`" else ""
            parts.append((lead, text))
            size += len(lead) + len(text)
            tail, after_inline = text[-1], False
        if match is None:
            break
        done = match.end()
        number = int(match[1])
        if number >= len(codes) or number in used:
            continue
        used.add(number)
        code = codes[number]
        lead = " " if code.info is None and tail in ("\\", "`") else ""
        parts.append((lead, code))
        size += len(lead) + measure(code, code.text)
        tail, after_inline = "`", code.info is None

    # Cut text ends in "…", or in a line break and "…" after a fenced block.
    cut = size > limit
    room = limit - cut
    out: list[str] = []
    twin: list[str] = []
    length = 0
    prose_from = 0
    last: _Code | None = None
    for lead, piece in parts:
        if isinstance(piece, str):
            text = (lead + piece)[: room - length]
            out.append(text)
            twin.append(text)
            prose_from = length
            length += len(text)
            if text.strip():
                last = None
            if len(text) < len(lead) + len(piece):
                break
            continue
        space = room - length - len(lead) - (cut and piece.info is not None)
        fits = measure(piece, piece.text) <= space
        kept = piece.text if fits else _fit(piece, space, measure)
        if not (fits or kept):
            break
        token = f"\ue000{len(tokens)}\ue001"
        tokens[token] = _read_back(piece, kept)
        written = lead + render(piece, kept)
        out.append(written)
        twin.append(lead + render(piece, token))
        length += len(written)
        last = piece
        if not fits:
            break
    if not cut:
        return "".join(out), "".join(twin)
    ending = "\n…" if last is not None and last.info is not None else "…"
    body, twin_body = "".join(out).rstrip(), "".join(twin).rstrip()
    if last is None:
        # The text ends in prose, the same in both: a URL GitHub would link running into
        # its end would take the "…" too (and a cut one would link elsewhere).
        dropped = len(body) - _url_free_end(body, prose_from)
        if dropped:
            body = body[: len(body) - dropped].rstrip()
            twin_body = twin_body[: len(twin_body) - dropped].rstrip()
    return body + ending, twin_body + ending


def _fit(code: _Code, space: int, measure: Callable[[_Code, str], int]) -> str:
    """A start of ``code``'s text, as GitHub shows it, that takes at most ``space``
    characters written out ("" for none)."""
    room = space - measure(code, "")
    if code.info is None:
        if code.text[:1] == " " == code.text[-1:] and code.text.strip(" "):
            # GitHub drops a space at both ends: cut what it shows, between both.
            kept = code.text[1:-1][: max(room - 2, 0)]
            return f" {kept} " if kept.strip(" ") else ""
        if code.text[:1] == "`":
            room -= 2  # padded at both ends
        kept = code.text[: max(room, 0)]
        if kept[-1:] == "`" and code.text[:1] != "`":
            kept = kept[:-1]  # one shorter, unpadded
            if kept[-1:] == "`":
                kept = code.text[: max(room - 2, 0)]  # padded
        return kept
    # Each character takes one; a line break also repeats the block's lead.
    used = 0
    for index, char in enumerate(code.text):
        used += 1 + (len(code.lead) if char == "\n" else 0)
        if used > room:
            return code.text[:index]
    return code.text


def _read_back(code: _Code, text: str) -> tuple[bool, str]:
    """What GitHub reads in ``code`` written with ``text``: whether it is a block, and its
    content. A block's lines each end in a line break; inline code loses a space at both
    ends when it has one at both and is not all spaces (CommonMark 0.31, 6.1), which is
    also what drops the padding ``_assemble`` puts around a backtick at either end."""
    if code.info is not None:
        return True, text + "\n"
    padded = text[:1] == "`" or text[-1:] == "`"
    if not padded and text[:1] == " " == text[-1:] and text.strip(" "):
        return False, text[1:-1]
    return False, text


def _read(markdown: str) -> tuple[str, list[tuple[bool, str]]] | None:
    """How GitHub's parser (cmark-gfm) reads ``markdown``: its HTML with the content of
    each code element left out, and those elements in order (whether each is a block, and
    its content); ``None`` when it cannot read the text (lone surrogates, which JSON can
    carry)."""
    try:
        html = cmarkgfm.github_flavored_markdown_to_html(
            markdown, options=Options.CMARK_OPT_FOOTNOTES
        )
    except UnicodeEncodeError:
        return None
    codes: list[tuple[bool, str]] = []

    def leave_out(match: re.Match[str]) -> str:
        if match[1] is not None:
            codes.append((True, unescape(match[2])))
            return match[1]
        codes.append((False, unescape(match[3])))
        return "<code>"

    return _RENDERED_CODE.sub(leave_out, html), codes


def _renders_as_twin(text: str, twin: str, tokens: Mapping[str, tuple[bool, str]]) -> bool:
    """Whether GitHub's parser reads ``text`` as it reads ``twin``, the same Markdown with
    the content of each kept code a token: alike outside code elements, the same code
    elements elsewhere, and where each token stands exactly the code ``tokens`` gives for
    it, every token found once. Code whose delimiter the text before it takes (a link
    title, a tag, a reference defined elsewhere) reads unlike a token, and no code element
    of the prose can stand in for kept code."""
    read, twin_read = _read(text), _read(twin)
    if read is None or twin_read is None:
        return False
    (html, codes), (twin_html, twin_codes) = read, twin_read
    if html != twin_html or len(codes) != len(twin_codes):
        return False
    found: set[str] = set()
    for code, (block, content) in zip(codes, twin_codes, strict=True):
        token = content.removesuffix("\n") if block else content
        if token not in tokens:
            if code != (block, content):
                return False
        elif code != tokens[token] or token in found:
            return False
        else:
            found.add(token)
    return len(found) == len(tokens)


def _inline_links(text: str, keep: Callable[[str], bool]) -> str:
    """``text`` without inline images, and with the text alone of each inline link whose
    destination ``keep`` refuses (protocol-relative and relative ones included).

    Every unescaped ``](`` ends a link's text, which may hold paired brackets: the text
    opens at the ``[`` balancing it, and an unescaped ``!`` before that makes an image.
    A ``](`` with no such ``[`` loses its destination unless ``keep`` takes it, so no
    link survives whatever bracket nesting or code span Markdown would read around it.
    A link whose ``(...)`` holds a bracket is not kept, whatever its destination: what
    follows the destination there may be no title, so Markdown makes no link of it and
    reads the brackets as links of their own.

    One scan pairs the brackets and parentheses; each ``](`` is then judged once, and
    what goes is marked and dropped together at the end.
    """
    if "](" not in text:
        return text
    openers: dict[int, int] = {}
    """Unescaped ``]`` -> the unescaped ``[`` balancing it."""
    closers: dict[int, int] = {}
    """Unescaped ``(`` -> the unescaped ``)`` balancing it."""
    brackets: list[int] = []
    parens: list[int] = []
    backslashes = 0
    for index, char in enumerate(text):
        if char == "\\":
            backslashes += 1
            continue
        if backslashes % 2 == 0:
            if char == "[":
                brackets.append(index)
            elif char == "]" and brackets:
                openers[index] = brackets.pop()
            elif char == "(":
                parens.append(index)
            elif char == ")" and parens:
                closers[parens.pop()] = index
        backslashes = 0
    drop = [0] * (len(text) + 1)

    def mark(start: int, end: int) -> None:
        drop[start] += 1
        drop[end] -= 1

    start = 0
    while (close := text.find("](", start)) >= 0:
        if _escaped(text, close):
            start = close + 1
            continue
        closing = closers.get(close + 1)
        if closing is not None:
            url = _url(_DESTINATION.match(text, close + 2, closing))
            end = closing + 1
        else:
            match = _DESTINATION.match(text, close + 2)
            url, end = _url(match), match.end()
        opener = openers.get(close)
        if opener and text[opener - 1] == "!" and not _escaped(text, opener - 1):
            mark(opener - 1, end)
        elif keep(url) and not _BRACKET.search(text, close + 2, end):
            pass
        elif opener is None:
            mark(close + 1, end)
        else:
            mark(opener, opener + 1)
            mark(close, end)
        start = max(end, close + 1)
    kept: list[str] = []
    depth = 0
    for index, char in enumerate(text):
        depth += drop[index]
        if not depth:
            kept.append(char)
    return "".join(kept)


def _escaped(text: str, index: int) -> bool:
    """Whether an odd run of backslashes precedes ``text[index]``."""
    before = index
    while before > 0 and text[before - 1] == "\\":
        before -= 1
    return (index - before) % 2 == 1


def _url(match: re.Match[str]) -> str:
    return match.group(1) if match.group(1) is not None else match.group(2)


def _html_tags(text: str) -> str:
    """``text`` without the tags of the elements in ``_HTML_ELEMENTS``, the text between
    them kept. A tag runs to the next ``>``; without one it is not a tag."""
    parts: list[str] = []
    done = 0
    for match in _HTML_TAG.finditer(text):
        if match.start() < done:
            continue
        end = text.find(">", match.end())
        if end < 0:
            break
        parts.append(text[done : match.start()])
        done = end + 1
    return "".join(parts) + text[done:] if parts else text


def _drop_image_references(text: str) -> str:
    """``text`` without reference-style images, nor the definitions no remaining link
    refers to. Brackets whose label has no definition here are text, not an image; their
    ``!`` is escaped, so a definition elsewhere in the comment cannot make them one."""
    defined = {_label(label) for label in _DEFINITION_LINE.findall(text)}
    labels: set[str] = set()

    def drop(match: re.Match[str], label: str) -> str:
        if _label(label) not in defined:
            return match.group(1) + "\\" + match.group(0)[len(match.group(1)) :]
        labels.add(_label(label))
        return match.group(1)

    text = _MD_IMAGE_REFERENCE.sub(lambda m: drop(m, m.group(3) or m.group(2)), text)
    text = _MD_IMAGE_SHORTCUT.sub(lambda m: drop(m, m.group(2)), text)
    if not labels:
        return text
    body = _DEFINITION_LINE.sub("", text)
    unused = labels - {_label(label) for label in _BRACKETED.findall(body)}
    return _DEFINITION_LINE.sub(lambda m: "" if _label(m.group(1)) in unused else m.group(0), text)


_LABEL_LINE = re.compile(rf"\n{_CONTAINERS}")
"""A line break inside a label, with the container markers opening the next line."""


def _label(label: str) -> str:
    """A link label as Markdown matches it: case and runs of whitespace do not matter, nor
    the container markers opening each later line of a label in a block quote or list item
    (``[foo\\n> bar]`` in a block quote is ``[foo bar]``)."""
    return " ".join(_LABEL_LINE.sub(" ", label).split()).casefold()


def _in_repo(url: str, repo: str) -> bool:
    """Whether ``url`` is an absolute GitHub URL inside ``repo``, both as written and as
    GitHub reads a link destination (backslash escapes and HTML entities decoded). A path
    a browser would normalize (``.`` or ``..`` segments, backslashes, percent-encoded dots
    or slashes) may leave the repository and counts as outside."""
    decoded = unescape(_ESCAPED_PUNCTUATION.sub(r"\1", url))
    return _inside(url, repo) and _inside(decoded, repo)


def _inside(url: str, repo: str) -> bool:
    if not re.match(r"(?:https?://|www\.)", url, re.IGNORECASE):
        return False
    rest = _URL_HOST.sub("", url).casefold()
    path = re.split(r"[?#]", rest, maxsplit=1)[0]
    if "\\" in path or _ENCODED_SEPARATOR.search(path):
        return False
    if any(segment in (".", "..") for segment in path.split("/")):
        return False
    base = f"github.com/{repo.casefold()}"
    return rest == base or (rest.startswith(base) and rest[len(base)] in "/#?")


def _links_only_inside(markdown: str, repo: str) -> bool:
    """Whether GitHub's parser reads ``markdown`` as showing no image and linking only
    into ``repo`` or within the comment (a footnote). Raw HTML is left out: the cleaning
    drops every tag that could link or show media. An ``ftp:`` link counts as text: GitHub
    drops it, however it is written, where cmark-gfm makes one of a bare ``ftp://``."""
    try:
        html = cmarkgfm.github_flavored_markdown_to_html(
            markdown, options=Options.CMARK_OPT_FOOTNOTES
        )
    except UnicodeEncodeError:
        return False
    for match in _LINK_OR_IMAGE.finditer(html):
        if match[1] is None:
            return False
        href = unescape(match[1])
        if not (href.startswith("#") or href[:4].casefold() == "ftp:" or _in_repo(href, repo)):
            return False
    return True


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


# Rendering ----------------------------------------------------------------------------


def render_comment(report: Mapping[str, Any], style: CommentStyle) -> str:
    """The issue comment for ``report``: skeleton first, the explanation last.

    Agent-written fields keep their code, each read as holding exactly that code, and
    GitHub's parser must read the whole comment as it reads its twin (see
    ``_renders_as_twin``), since one field can change how another reads: a reference
    defined in one can take the delimiter of code in another. Otherwise every field is
    cleaned whole, its code as prose. Either way GitHub's parser must read the comment as
    showing no image and linking only into the repository (``_links_only_inside``), or
    every field is cleaned with no markup left (see ``sanitize``)."""
    tokens: dict[str, tuple[bool, str]] = {}
    twins: list[str] = []
    held = True

    def kept(one_line: bool) -> Callable[[str], str]:
        def clean(text: str) -> str:
            nonlocal held
            result = _keep_code(
                text,
                reporter=style.reporter,
                repo=style.repo,
                limit=style.explanation_limit,
                one_line=one_line,
                tokens=tokens,
            )
            if result is None:
                held = False
                return ""
            twins.append(result[1])
            return result[0]

        return clean

    def whole(one_line: bool, bare: bool = False) -> Callable[[str], str]:
        def clean(text: str) -> str:
            return _clean_all(
                text,
                reporter=style.reporter,
                repo=style.repo,
                limit=style.explanation_limit,
                one_line=one_line,
                bare=bare,
            )

        return clean

    comment = _comment(report, style, kept(False), kept(True), whole(True))
    if held:
        order = iter(twins)
        twin = _comment(report, style, lambda _: next(order), lambda _: next(order), whole(True))
        if _renders_as_twin(comment, twin, tokens) and _links_only_inside(comment, style.repo):
            return comment
    comment = _comment(report, style, whole(False), whole(True), whole(True))
    if _links_only_inside(comment, style.repo):
        return comment
    return _comment(
        report, style, whole(False, bare=True), whole(True, bare=True), whole(True, bare=True)
    )


def _comment(
    report: Mapping[str, Any],
    style: CommentStyle,
    clean: Callable[[str], str],
    line: Callable[[str], str],
    plain: Callable[[str], str],
) -> str:
    """``render_comment`` with ``clean`` for agent-written fields, ``line`` for those shown
    on one line, and ``plain`` for those shown as code."""
    h = _headings(style.language)
    lines = [f"### {h.title}", ""]
    primary = report.get("primary")
    if primary:
        heading = f"**{h.classification}:** {code_span(primary)}"
        if primary == "bug" and report.get("priority"):
            heading += f" · **{h.priority}:** {code_span(report['priority'])}"
        lines += [heading, ""]
    if report.get("duplicate_of"):
        lines += [f"**{h.duplicate_of}:** #{int(report['duplicate_of'])}", ""]
    if report.get("fixed_in"):
        lines += [f"**{h.fixed_in}:** {line(report['fixed_in'])}", ""]
    if primary == "duplicate":
        lines += [h.duplicate_note_closed if report.get("closes") else h.duplicate_note, ""]
    sections: Mapping[str, Callable[[], list[str]]] = {
        "reproduction": lambda: _reproduction(report, h, clean, style.explanation_limit),
        "platform_unavailable": lambda: _platform_unavailable(report, h, clean, plain),
        "stopped": lambda: _stopped(report, h, clean),
    }
    if report.get("kind") in sections:
        lines += sections[report["kind"]]()
    missing = [line(item) for item in report.get("missing_info") or ()]
    if missing := [item for item in missing if item]:
        lines += [f"**{h.missing_info}:**", "", *(f"- {item}" for item in missing), ""]
    paragraphs = [report.get("explanation") or ""]
    if not _unconfirmed(report):
        paragraphs.append(report.get("reproduction_explanation") or "")
    explanation = clean("\n\n".join(p.strip() for p in paragraphs if p.strip()))
    if explanation:
        lines += [f"**{h.details}:**", "", explanation, ""]
    return "\n".join(lines).rstrip() + "\n"


def _stopped(report: Mapping[str, Any], h: _Headings, clean: Callable[[str], str]) -> list[str]:
    notice = (
        h.stopped_intended if report.get("stop") == "intended_design" else h.stopped_not_an_issue
    )
    lines = [notice, ""]
    quote = clean(report.get("stop_quote") or "")
    if quote:
        lines += [f"**{h.stop_quote}:**", "", *(f"> {row}" for row in quote.split("\n")), ""]
    return lines


def _reproduction(
    report: Mapping[str, Any], h: _Headings, clean: Callable[[str], str], limit: int
) -> list[str]:
    reproduced = report.get("outcome") == "reproduced"
    lines = [f"**{h.reproduction}:** {h.reproduced if reproduced else h.not_reproduced}", ""]
    if _unconfirmed(report):
        # The audit did not confirm the run: none of the agent's account of it is shown.
        return [*lines, h.unconfirmed, ""]
    if report.get("summary") and (summary := clean(report["summary"])):
        lines += [summary, ""]
    commands = report.get("commands") or []
    if commands:
        lines += [f"**{h.commands}:**", ""]
    for command in commands:
        output = _truncate(command["output_excerpt"].rstrip(), limit)
        lines += [
            fenced(f"$ {command['command']}\n{output}".rstrip(), "console"),
            f"{h.exit_code}: {code_span(str(command['exit_code']))}",
            "",
        ]
    return lines


def _unconfirmed(report: Mapping[str, Any]) -> bool:
    return report.get("audit") == "failed"


def _platform_unavailable(
    report: Mapping[str, Any],
    h: _Headings,
    clean: Callable[[str], str],
    plain: Callable[[str], str],
) -> list[str]:
    platforms = ", ".join(code_span(plain(p)) for p in report.get("required_platforms") or ())
    lines = [
        f"**{h.reproduction}:** {h.platform_unavailable}",
        "",
        f"**{h.required_platform}:** {platforms}",
        "",
    ]
    if report.get("static_findings") and (findings := clean(report["static_findings"])):
        lines += [f"**{h.static_findings}:**", "", findings, ""]
    refs = [ref for ref in map(_code_ref, report.get("code_refs") or ()) if ref]
    if refs:
        lines += [f"**{h.code_refs}:** " + ", ".join(code_span(ref) for ref in refs), ""]
    return lines


def _code_ref(ref: str) -> str | None:
    """``ref`` as shown in a comment: its path and line or symbol, nothing after them."""
    match = _CODE_REF.match(ref.strip().strip("`"))
    return match.group(0) if match else None
