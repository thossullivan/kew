"""Every shipped runner declares who performs GitHub publication."""

import pytest

from kew.runners.claude_code import ClaudeCodeRunner
from kew.runners.custom import CustomRunner


@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (ClaudeCodeRunner(), "agent"),
        (CustomRunner(), "host"),
    ],
)
def test_existing_runners_declare_their_publication_style(runner, expected):
    assert runner.publication_style == expected
