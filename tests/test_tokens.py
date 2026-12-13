"""`cli/tokens.py` — the design system's own behaviour.

Truncation and colour stripping are the two places where "it looked right on my
terminal" is not evidence. Both are asserted here against a forced terminal and
against scripts that are not one column per character.
"""

from __future__ import annotations

import pytest
from rich.cells import cell_len
from rich.text import Text

from fabricsensei.cli import render, tokens
from fabricsensei.cli.screens import brand

# -- truncation ---------------------------------------------------------


def test_truncation_keeps_both_ends() -> None:
    assert tokens.truncate_middle("abcdefghijklmnop", 9) == "abcd…mnop"
    assert tokens.truncate_middle("short", 20) == "short"
    # The head bias keeps the block a person recognises.
    tenant = "11111111-2222-3333-4444-555555555555"
    shortened = tokens.truncate_middle(tenant, 13, head=8)
    assert shortened.startswith("11111111")
    assert shortened.endswith("5555")
    wide = "販売分析ダッシュボード"
    shortened = tokens.truncate_middle(wide, 10)
    assert shortened.startswith(wide[0])
    assert shortened.endswith(wide[-1])
    assert "…" in shortened


@pytest.mark.parametrize(
    "value",
    [
        "販売分析ダッシュボード販売分析ダッシュボード",
        "Sales 販売 Überblick — Ω",
        "🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀🚀",
    ],
)
def test_truncation_never_exceeds_the_width_it_was_given(value: str) -> None:
    """Measured in cells, not characters.

    A wide-glyph name sliced by index is twice the width it was cut to fit,
    which pushes the table past the terminal and re-wraps every row.
    """
    for limit in (6, 10, 14, 20):
        assert cell_len(tokens.truncate_middle(value, limit)) <= limit
        # The screens' own cut holds the same rule, and a narrow label is cut
        # as before.
        assert cell_len(brand.cut(value, limit)) <= limit
        assert brand.cut(value, limit).endswith("…")
    # No width, no text: not even the ellipsis.
    assert brand.cut(value, 0) == brand.cut(value, -1) == ""
    assert brand.cut("abcdefgh", 6) == "abcde…"
    assert brand.cut("abcdef", 6) == "abcdef"


# -- colour stripping ---------------------------------------------------


def styled(console) -> str:
    with console.capture() as capture:
        console.print(Text("board", style="bold #249D87"))
        console.print("dim line", style="dim")
    return capture.get()


def test_a_terminal_is_styled_and_a_forced_one_answers_the_tty_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The controls: without NO_COLOR a real terminal does get escape codes."""
    assert "\x1b[" in styled(render.console(force_terminal=True))
    monkeypatch.setattr(render, "stdout_is_tty", lambda: True)
    assert render.plain_output() is False, "the seam decides, and it can say yes"
    # `force_terminal=True` is a terminal, so it keeps the styling it forced.
    monkeypatch.setattr(render, "stdout_is_tty", lambda: False)
    assert "\x1b[" in styled(render.console(force_terminal=True))


def test_no_color_json_mode_and_a_pipe_strip_every_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`no_color` alone leaves bold and dim behind; the ANSI encoder is off.

    Asserted against a **forced** terminal: off a TTY rich emits nothing either
    way, so a test that does not force one proves nothing at all.
    """
    assert "\x1b[" not in styled(render.console(json_mode=True, force_terminal=True))
    for value in ("1", ""):  # honoured for any value
        monkeypatch.setenv("NO_COLOR", value)
        assert render.no_color() is True, repr(value)
        assert "\x1b[" not in styled(render.console(force_terminal=True)), repr(value)
    # Off a TTY the console is stripped, with no `NO_COLOR` in the room.
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setattr(render, "stdout_is_tty", lambda: False)
    assert render.plain_output() is True
    assert "\x1b[" not in styled(render.console())


# -- the sparkline ------------------------------------------------------


def test_the_sparkline_runs_from_the_lowest_step_to_the_highest() -> None:
    assert tokens.sparkline([]) == ""
    assert tokens.sparkline([5, 5, 5]) == tokens.SPARK[0] * 3
    drawn = tokens.sparkline([1, 2, 3, 40])
    assert drawn[0] == tokens.SPARK[0]
    assert drawn[-1] == tokens.SPARK[-1]
