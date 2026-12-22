"""Stdlib-only aligned table renderer and bracket-markup escaper."""

from __future__ import annotations

import re
from collections.abc import Sequence

_MARKUP_BRACKET = re.compile(r"(\\*)\[([a-z#/@][^[]*?)\]")


def escape_markup(text: str) -> str:
    """Escape square-bracket markup tags identically to ``rich.markup.escape``."""
    return _MARKUP_BRACKET.sub(
        lambda m: f"{m.group(1)}{m.group(1)}\\[{m.group(2)}]", text
    )


def _pad_row(cells: Sequence[str], widths: Sequence[int]) -> str:
    padded = [cell.ljust(width) for cell, width in zip(cells, widths, strict=True)]
    return "  ".join(padded).rstrip()


def render_table(
    *,
    title: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> str:
    """Render an aligned plain-text CLI table using stdlib only."""
    str_rows = [[str(cell) for cell in row] for row in rows]
    widths = [
        max((len(col), *(len(row[i]) for row in str_rows)), default=len(col))
        for i, col in enumerate(columns)
    ]
    lines: list[str] = []
    if title:
        lines.append(title)
    header = _pad_row(columns, widths)
    lines.append(header)
    lines.append("  ".join("-" * w for w in widths))
    lines.extend(_pad_row(row, widths) for row in str_rows)
    return "\n".join(lines)
