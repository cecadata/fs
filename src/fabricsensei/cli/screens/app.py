"""The Textual apps the screens open in (`cli/screens/host.py`).

Its own module, so `host.py` imports no Textual: every command reads
`host.wants_screen`, and only the one that opens a screen pays for Textual.

Every screen runs in a `NativeApp`: the terminal's own colours (#274, ADR 0003
§9). `ansi_color=True` sends ANSI colours as they are, so the terminal's theme
picks each shade, and the ANSI theme of Textual sets every ground, surface and
panel to `ansi_default`, the terminal's own background.
"""

from __future__ import annotations

from collections.abc import Callable

from textual.app import App
from textual.await_complete import AwaitComplete
from textual.binding import Binding
from textual.screen import Screen

from fabricsensei.cli.tokens import CSS_GROUND

#: The Textual theme of every screen. Its ground, surface and panel are all
#: `ansi_default`. Textual has a dark and a light ANSI theme, and nothing
#: tells the app which one the terminal is. The two differ in widget defaults
#: only (the scrollbar, the input cursor), and those are ANSI names in both.
THEME = "ansi-dark"


class NativeApp(App[None]):
    """An app on the terminal's own colours: no fixed ground, no fixed ink."""

    CSS = f"Screen {{ background: {CSS_GROUND}; }}"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("q", "quit", show=False)]

    def __init__(self) -> None:
        super().__init__(ansi_color=True)
        self.theme = THEME


class ScreenApp(NativeApp):
    """One screen on its own: its last `esc` or `q` goes back to the shell."""

    def __init__(self, screen: Callable[[], Screen[None]]) -> None:
        super().__init__()
        self._make = screen

    def on_mount(self) -> None:
        self.push_screen(self._make())

    def pop_screen(self) -> AwaitComplete:
        # The screens pop themselves on `esc`. With nothing under them but the
        # app's empty default screen, that pop is the way out.
        if len(self.screen_stack) <= 2:
            self.exit()
        return super().pop_screen()
