"""Pre-publish implementer self-check: the reviewer's rubric, before round 1."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path

from kew.review_contract import load_reviewer_prompt

_logger = logging.getLogger(__name__)

SELF_CHECK_HEADING = "## Pre-Publish Self-Check"
"""Heading of the rendered section. Also how a run reports that it rendered."""

# The rubric's output contract, matched by vocabulary rather than by heading
# name.
_OUTPUT_CONTRACT = re.compile(
    r"(?i:\b(?:verdict|sidecar|unverifiable|criteria_results|acceptance_executed"
    r"|acceptance_evidence|acceptance_reason|output_digest|head_sha)\b)"
    r"|\b(?:READY|NEEDS_CHANGES)\b"
)

# One fence boundary of :func:`kew.prompt.make_sentinel`, anchored to a whole
# line.
_SENTINEL = re.compile(r"^<<<KEW-UNTRUSTED-[0-9a-f]{32}>>>$", re.MULTILINE)
_HEADING_LINE = re.compile(rf"^{re.escape(SELF_CHECK_HEADING)}\s*$", re.MULTILINE)

_HEADING = re.compile(r"^##\s+(?P<title>.+?)\s*$")
_ITEM = re.compile(r"^(?:[-*]|\d+\.)\s")
_FENCE = re.compile(r"^\s*```")

_PREAMBLE = """{heading}

Your last step, and ONE bounded pass: no loop, no second opinion, and no
substitute for a review round — the adversarial review still runs after you.

Read your own change the way that reviewer will read it, pinned to the merge
base:

```
git diff {base_ref}...HEAD
```

That three-dot diff IS the change under review. A diff of the working tree
alone shows only what you have not committed yet, so it is not what the
reviewer sees; if `{base_ref}` is absent here, this checkout has no `origin`
remote and the bare branch name is the base.

Check that diff against the rubric below, fix what fails, then re-run the
verification commands above. Then stop: do NOT write a judgement, a findings
list, or any machine-readable result file. Recording findings is the review
stage's job, and a judgement of your own is not an input to it."""

_CRITERIA = """### Acceptance criteria to confirm in the diff

For each id, confirm the diff meets it AND carries a test that proves it:

{ids}"""

_CHECKLIST = """### The reviewer's own checklist

Quoted from the pinned reviewer rubric (sha {sha}) — the rubric this diff will
actually be reviewed against, with its judgement and reporting contract
removed, because none of that is yours to produce:

{checklist}"""


def _host_authored(prompt: str) -> str:
    """*prompt* with every sentinel-fenced untrusted span removed."""
    host: list[str] = []
    opened: str | None = None
    cursor = 0
    for match in _SENTINEL.finditer(prompt):
        if opened is None:
            host.append(prompt[cursor : match.start()])
            opened = match.group()
        elif match.group() == opened:
            opened = None
        cursor = match.end()
    if opened is None:
        host.append(prompt[cursor:])
    return "".join(host)


def _split_blocks(lines: Sequence[str]) -> list[tuple[str, list[str]]]:
    """Section body as ``(separator_before, lines)`` blocks.

    ``separator_before`` records the blank line that stood between this block
    and the previous one.
    """
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    sep = ""
    fenced = False
    for line in lines:
        if fenced and current is not None:
            current.append(line)
            fenced = not _FENCE.match(line)
            continue
        if not line.strip():
            current, sep = None, "\n\n"
            continue
        if current is None or _ITEM.match(line) or _FENCE.match(line):
            current = []
            blocks.append((sep, current))
            sep = "\n"
        current.append(line)
        fenced = bool(_FENCE.match(line))
    return blocks


def _render_section(title: str, body: Sequence[str]) -> str:
    """One rubric section as the implementer reads it, output contract removed.

    Empty when every block in it was output contract.
    """
    kept = [
        (sep, lines)
        for sep, lines in _split_blocks(body)
        if not _OUTPUT_CONTRACT.search("\n".join(lines))
    ]
    if not kept:
        return ""
    out = f"### {title}"
    for index, (sep, lines) in enumerate(kept):
        out += ("\n\n" if index == 0 else sep or "\n\n") + "\n".join(lines)
    return out


def _sections(prompt_text: str) -> list[tuple[str, list[str]]]:
    """The rubric's ``##`` sections as ``(title, body lines)``.

    The frontmatter and the ``#`` preamble are deliberately dropped.
    """
    sections: list[tuple[str, list[str]]] = []
    body: list[str] = []
    title: str | None = None
    for line in prompt_text.splitlines():
        heading = _HEADING.match(line)
        if heading:
            if title is not None:
                sections.append((title, body))
            title, body = heading.group("title"), []
        elif title is not None:
            body.append(line)
    if title is not None:
        sections.append((title, body))
    return sections


def rubric_checklist(prompt_text: str) -> str:
    """The rubric's review-focus sections, with its output contract removed."""
    rendered = (
        _render_section(title, body)
        for title, body in _sections(prompt_text)
        if not _OUTPUT_CONTRACT.search(title)
    )
    return "\n\n".join(section for section in rendered if section)


def self_check_section(
    *,
    base_ref: str,
    criterion_ids: Sequence[str] = (),
    rubric_root: Path | None = None,
) -> str:
    """The dispatch prompt's pre-publish self-check section, or ``""``.

    *base_ref* is the ref the diff is pinned to; *criterion_ids* are the ids of
    the plan kew recorded for the item (empty when it recorded none — the
    section still renders, without a criteria list).

    *rubric_root* is the checkout the rubric is read from, working tree and
    uncommitted bytes included (:func:`kew.review_contract.load_reviewer_prompt`):
    a copy deployed there wins over the packaged default. It MUST name an
    operator-controlled checkout. ``None`` ships the packaged artifact.

    Empty only when the loaded rubric states no review focus at all; that is
    logged.
    """
    prompt_text, sha = load_reviewer_prompt(base_ref_root=rubric_root)
    checklist = rubric_checklist(prompt_text)
    if not checklist:
        _logger.warning(
            "self-check: the reviewer rubric (sha %s) states no review focus "
            "once its verdict and reporting contract are removed, so this "
            "dispatch prompt carries no pre-publish self-check",
            sha[:12],
        )
        return ""
    parts = [_PREAMBLE.format(heading=SELF_CHECK_HEADING, base_ref=base_ref)]
    if criterion_ids:
        parts.append(_CRITERIA.format(ids="\n".join(f"- {i}" for i in criterion_ids)))
    parts.append(_CHECKLIST.format(sha=sha[:12], checklist=checklist))
    return "\n\n".join(parts)


def rendered_self_check(prompt: str) -> bool:
    """Whether *prompt* — the exact bytes a run was dispatched with — carries it.

    Only a HOST-authored heading counts.
    """
    return bool(_HEADING_LINE.search(_host_authored(prompt)))
