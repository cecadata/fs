"""The generated docs (#88): the command reference and the demo screenshots.

Nothing here is typed by hand:

- `docs/commands.md` is walked from the command tree by the walker of
  `fs --json --agent-info` (`cli/agent_info.py`). A command joins it the
  moment it is registered, under the name it is registered with.
- `docs/screens/start.svg` and `docs/screens/radar.svg` are the start screen
  and Radar on the fictional fleet (`FS_PROTOTYPE_FICTIONAL=1`), with an empty
  config folder, saved by Textual's `save_screenshot`. The clock is fixed at
  `MOMENT` in UTC, so the same code draws the same bytes on every machine.

`tests/test_docs_gen.py` fails when a committed file is not what this code
makes, and changes nothing. This script is the writer. Run it from the repo
root, then commit what it wrote:

    uv run python scripts/docs_gen.py

`FS_DOCS_UPDATE=1 uv run pytest tests/test_docs_gen.py` writes the same files
from inside the test run.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COMMANDS_MD = ROOT / "docs" / "commands.md"
SCREENS = ROOT / "docs" / "screens"
#: The terminal size of the screenshots: the size the screen tests use.
SIZE = (160, 44)
#: The one moment every screenshot is drawn at.
MOMENT = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)

HEADER = """\
# Command reference

Generated from the code by `scripts/docs_gen.py`. Do not edit it by hand.
`tests/test_docs_gen.py` fails when a command changes and this file does not.

`fs --help` and `fs <command> --help` print the same text in a terminal.
`fs --json --agent-info` gives it to an agent, with the output schema of
each command. For a first run, read the [quickstart](quickstart.md).
"""

# -- the command reference -------------------------------------------------


def _words(text: str | None) -> str:
    """One line of Markdown table text: no line break, no bare `|`."""
    return " ".join((text or "").replace("\b", "").split()).replace("|", "\\|")


def _paragraph(text: str) -> str:
    """The first paragraph of a help text: the rest is for a code reader."""
    return " ".join(text.replace("\b", "").split("\n\n", 1)[0].split())


def _usage(command: dict[str, Any]) -> str:
    words = [command["command"]]
    if command["group"]:
        words.append("<command>")
    for param in command["params"]:
        if param["kind"] == "argument":
            name = f"<{param['name']}>"
            words.append(name if param["required"] else f"[{name}]")
    if any(param["kind"] == "option" for param in command["params"]):
        words.append("[options]")
    return " ".join(words)


def _type(param: dict[str, Any]) -> str:
    if param["choices"]:
        return " \\| ".join(f"`{choice}`" for choice in param["choices"])
    kind = param["type"]
    return f"{kind}, repeatable" if param["repeatable"] else kind


def _table(params: list[dict[str, Any]]) -> list[str]:
    rows = [
        param
        for param in params
        if param["kind"] == "option" and "--help" not in param["flags"]
    ]
    if not rows:
        return []
    out = ["| Option | Type | What it does |", "|---|---|---|"]
    for param in rows:
        flags = ", ".join(f"`{flag}`" for flag in param["flags"])
        out.append(f"| {flags} | {_type(param)} | {_words(param['help'])} |")
    return [*out, ""]


def _arguments(params: list[dict[str, Any]]) -> list[str]:
    out = [
        f"- `<{param['name']}>`: {_words(param['help']) or 'see the usage line.'}"
        for param in params
        if param["kind"] == "argument"
    ]
    return [*out, ""] if out else []


def commands_md() -> str:
    """The command reference, as Markdown, from the registered commands."""
    import typer

    from fabricsensei.cli import SECTIONS, app
    from fabricsensei.cli.agent_info import document

    tree = document(typer.main.get_command(app))
    out = [HEADER, "## Options of `fs` itself", ""]
    out.append("They go before the command: `fs --json blip acme`.")
    out.append("")
    out.extend(_table(tree["options"]))
    out.append("## Exit codes")
    out.append("")
    out.extend(f"- `{code}`: {words}." for code, words in tree["exit_codes"].items())
    out.append("")
    commands = tree["commands"]
    sections = [*SECTIONS, *sorted({c["section"] or "Other" for c in commands})]
    for section in dict.fromkeys(sections):
        rows = [c for c in commands if (c["section"] or "Other") == section]
        if not rows:
            continue
        out.extend([f"## {section}", ""])
        for command in rows:
            level = "#" * (2 + len(command["path"]))
            out.extend([f"{level} `{command['command']}`", ""])
            if words := _paragraph(command["help"]):
                out.extend([words, ""])
            out.extend(["```", _usage(command), "```", ""])
            out.extend(_arguments(command["params"]))
            out.extend(_table(command["params"]))
            if command["exit_codes"]:
                codes = ", ".join(f"`{code}`" for code in command["exit_codes"])
                out.extend([f"Exit codes: {codes}.", ""])
    return "\n".join(out).rstrip() + "\n"


# -- the demo screenshots --------------------------------------------------


class _Frozen(type):
    """`isinstance(x, datetime)` stays true for a real `datetime` value."""

    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, _REAL)


_REAL = datetime


class FrozenDatetime(datetime, metaclass=_Frozen):
    """`datetime`, except that `now()` is always `MOMENT`."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return _REAL.fromtimestamp(MOMENT.timestamp(), tz)


@contextlib.contextmanager
def demo_world(config_dir: Path) -> Iterator[None]:
    """The world of the screenshots, put back as it was on the way out.

    - An empty config folder, the fictional fleet on, no `NO_COLOR`.
    - The clock at `MOMENT`, in UTC: every module of `fs` that reads
      `datetime.now` reads `MOMENT`.
    """
    from fabricsensei.cli.screens import radar, start  # noqa: F401 - loaded first
    from fabricsensei.core import demo
    from fabricsensei.core.config import CONFIG_DIR_ENV

    env = {CONFIG_DIR_ENV: str(config_dir), demo.FICTIONAL_ENV: "1", "TZ": "UTC"}
    kept_env = {key: os.environ.get(key) for key in (*env, "NO_COLOR")}
    patched = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith("fabricsensei")
        and getattr(module, "datetime", None) is _REAL
    ]
    os.environ.update(env)
    os.environ.pop("NO_COLOR", None)
    time.tzset()
    for module in patched:
        module.datetime = FrozenDatetime
    try:
        yield
    finally:
        for module in patched:
            module.datetime = _REAL
        for key, value in kept_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        time.tzset()


Rest = Callable[[Any], Awaitable[None]]


async def _rest(pilot: Any) -> None:
    """Wait until every message is handled and every worker has ended."""
    quiet = 0
    while quiet < 8:
        await pilot.pause(0)
        if all(worker.is_finished for worker in pilot.app.workers):
            quiet += 1
        else:
            await pilot.app.workers.wait_for_complete()
            quiet = 0


def demo_apps() -> dict[str, Any]:
    """The two apps of the demo, by the file name of their screenshot.

    The start screen as bare `fs` opens it, with the title's light still, and
    Radar as `fs radar` opens it on the fictional fleet."""
    from fabricsensei.cli.screens import radar, start

    return {
        "start.svg": start.StartApp(start.StartScreen(sweep=False)),
        "radar.svg": radar.RadarApp([], fictional=True),
    }


async def save_screens(
    out: Path, rest: Rest = _rest, look: Callable[[str, Any], None] | None = None
) -> list[Path]:
    """Save the screenshot of each demo app into `out`. Call it inside
    `demo_world`. `look` sees each app while it runs, for a test."""
    out.mkdir(parents=True, exist_ok=True)
    saved = []
    for name, app in demo_apps().items():
        async with app.run_test(size=SIZE) as pilot:
            await rest(pilot)
            if look:
                look(name, pilot.app)
            saved.append(Path(pilot.app.save_screenshot(name, path=str(out))))
    return saved


def main() -> int:
    COMMANDS_MD.write_text(commands_md(), encoding="utf-8")
    with tempfile.TemporaryDirectory() as empty, demo_world(Path(empty) / "config"):
        asyncio.run(save_screens(SCREENS))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
