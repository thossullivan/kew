"""Tests for stdlib table rendering and markup escaping."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from kew._table import escape_markup, render_table


def test_render_table_aligns_columns_and_includes_title() -> None:
    out = render_table(
        title="kew health (window 7d)",
        columns=("check", "status", "summary"),
        rows=[
            ("meter", "PASS", "ok"),
            ("audit_chain", "WARN", "unanchored"),
        ],
    )
    lines = out.splitlines()
    assert lines[0] == "kew health (window 7d)"
    assert "check" in lines[1] and "status" in lines[1] and "summary" in lines[1]
    assert lines[2].startswith("-----")
    assert "meter" in lines[3] and "PASS" in lines[3]
    assert "audit_chain" in lines[4] and "WARN" in lines[4]


def test_escape_markup_neutralizes_tag_like_brackets_without_touching_plain_text() -> (
    None
):
    assert escape_markup("[red]boom[/red]") == r"\[red]boom\[/red]"
    assert escape_markup("plain [123] text") == "plain [123] text"
    assert escape_markup(r"\[bold]") == r"\\\[bold]"


@settings(max_examples=40)
@given(
    rows=st.lists(
        st.tuples(
            st.text(min_size=0, max_size=12, alphabet="abc123_-"),
            st.text(min_size=0, max_size=8, alphabet="PASSWARNFAIL"),
        ),
        max_size=10,
    )
)
def test_render_table_preserves_every_row_count_and_cell(
    rows: list[tuple[str, str]],
) -> None:
    out = render_table(title="t", columns=("name", "state"), rows=rows)
    lines = out.split("\n")
    assert len(lines) == 3 + len(rows)
    for idx, (name, state) in enumerate(rows):
        assert name in lines[3 + idx]
        assert state in lines[3 + idx]
