"""Copy (`c`) for every screen (#184).

Textual's `copy_to_clipboard` sends an OSC 52 escape, and some terminals
ignore it (Apple's Terminal does). So a copy tries the system clipboard tool
first, and sends OSC 52 too. The hint line says `copied` only when a tool took
the text: an escape that was sent proves nothing, so its line does not claim
success.

The text goes to the tool on stdin, never on the command line, with no shell
and a short timeout. No copied text is logged.
"""

from __future__ import annotations

import shutil
import subprocess
import sys

from rich.text import Text
from textual.app import App

from fabricsensei.cli.tokens import TEAL, WARN_AMBER

SYSTEM = "system"
TERMINAL = "terminal"
NOTHING = "nothing"

TIMEOUT_S = 2.0


def tools(platform: str | None = None) -> list[list[str]]:
    """The clipboard tools to try, in order, for one platform."""
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return [["pbcopy"]]
    if platform.startswith("win"):
        return [["clip"]]
    return [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "-b"],
    ]


def _encode(argv: list[str], text: str) -> bytes:
    # `clip` reads UTF-16 with a byte order mark as Unicode. The others read
    # UTF-8.
    return text.encode("utf-16" if argv[0] == "clip" else "utf-8")


def copy_with(argvs: list[list[str]], text: str) -> bool:
    """Give `text` to the first tool that takes it. True when one did."""
    for argv in argvs:
        program = shutil.which(argv[0])
        if program is None:
            continue
        try:
            done = subprocess.run(
                [program, *argv[1:]],
                input=_encode(argv, text),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False


def system_copy(text: str) -> bool:
    """The system clipboard of this machine. True when a tool took the text."""
    return copy_with(tools(), text)


def osc52(app: App, text: str) -> bool:
    """Send the OSC 52 escape. True when it was written to a terminal: that
    is no proof the terminal took it."""
    if getattr(app, "_driver", None) is None:
        return False
    try:
        app.copy_to_clipboard(text)
    except Exception:  # a copy never stops a screen
        return False
    return True


def copy(app: App, text: str) -> str:
    """Copy `text`: the system tool first, then OSC 52 as well.

    Returns `SYSTEM` when a tool took it, `TERMINAL` when only the escape was
    sent, and `NOTHING` when neither worked.
    """
    took = system_copy(text)
    sent = osc52(app, text)
    if took:
        return SYSTEM
    return TERMINAL if sent else NOTHING


def line(outcome: str, what: str | Text) -> Text:
    """The hint line of a copy. Only `SYSTEM` says `copied`, with `what`."""
    if outcome == SYSTEM:
        if isinstance(what, Text):
            return Text.assemble(("› copied ", TEAL), what)
        return Text.assemble(("› copied ", TEAL), (what, "dim"))
    if outcome == TERMINAL:
        return Text.assemble(
            ("› sent to the terminal clipboard", TEAL), (" · paste to check", "dim")
        )
    return Text("› could not copy", style=WARN_AMBER)
