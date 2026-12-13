"""A bare command on a terminal opens its screen (ADR 0004 §7).

`fs logs`, `fs clients`, `fs auth` and `fs connect` print for scripts and
agents, and open a screen for a person. The rule is one test, `wants_screen`:
a terminal on both ends, no `--json`, and no argument or flag the operator
typed. Anything else prints, as it did before the screens.

Each screen opens alone in `ScreenApp`. `esc` steps back one pane at a time,
and the `esc` that would leave the screen, or `q`, returns to the shell. The
start screen (`cli/screens/start.py`) pushes the same screens on its own stack
instead, so there the last `esc` goes back to the menu.

Logs is the real screen, on the activity journal. Clients and Auth are the
real screens, on `profiles.yml`. Connect is the real screen too: it explains
the wizard and reads nothing. Selftest is not here: it prints once and never
opens a screen (ADR 0003 §7.4).

This module imports no Textual: every command reads `wants_screen`, and a
command that prints must not pay for a screen it never opens. `ScreenApp`
lives in `cli/screens/app.py` and loads with the first screen.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    from textual.screen import Screen


def __getattr__(name: str) -> Any:
    """`host.ScreenApp`, loaded on first use with Textual."""
    if name == "ScreenApp":
        from fabricsensei.cli.screens.app import ScreenApp

        return ScreenApp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _typed_nothing(ctx: typer.Context | None) -> bool:
    """Whether every parameter of `ctx` and its parents kept its default."""
    while ctx is not None:
        for name in ctx.params:
            # By name: `ParameterSource` lives in click, or in typer's private
            # copy of it from typer 0.26 on, and `typer>=0.12` allows both.
            source = ctx.get_parameter_source(name)
            if source is not None and source.name != "DEFAULT":
                return False
        ctx = ctx.parent
    return True


def terminal() -> bool:
    """Both ends are a terminal: a screen reads keys from stdin and draws on
    stdout, so a pipe on either side means a script."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def wants_screen(ctx: typer.Context, *, json_mode: bool) -> bool:
    """A person at a terminal typed the bare command, and nothing else.

    An agent never lands in a screen: it has no terminal, or it asks for
    `--json`.
    """
    return not json_mode and terminal() and _typed_nothing(ctx)


def _logs() -> Screen[None]:
    from fabricsensei.cli.screens.logs import LogsScreen
    from fabricsensei.core.profiles import ProfileStore

    store = ProfileStore.load()
    try:
        resolved, _ = store.resolve()
    except Exception:  # noqa: BLE001 - a bad --profile was refused before this
        resolved = None
    return LogsScreen(
        list(store.profiles.values()), start=resolved.name if resolved else None
    )


def _clients() -> Screen[None]:
    from fabricsensei.cli.screens.clients import ClientsScreen

    return ClientsScreen()


def _auth() -> Screen[None]:
    from fabricsensei.cli.screens.auth import AuthScreen

    return AuthScreen()


def _connect() -> Screen[None]:
    from fabricsensei.cli.screens.connect import ConnectScreen

    return ConnectScreen()


#: The command name → its screen. Radar is not here: it is a screen with or
#: without arguments, and `fs radar` opens it itself.
SCREENS: dict[str, Callable[[], Screen[None]]] = {
    "logs": _logs,
    "clients": _clients,
    "auth": _auth,
    "connect": _connect,
}


def open_screen(name: str) -> None:
    """Run the screen of command `name` until the operator leaves it."""
    from fabricsensei.cli.screens.app import ScreenApp

    ScreenApp(SCREENS[name]).run()
