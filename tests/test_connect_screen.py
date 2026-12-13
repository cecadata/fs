"""Connect on real data (#170, ADR 0003 §7.3, steps of ADR 0004 §8).

The screen reads nothing, so most of it is proved on its drawing functions,
with no pilot. The pilot opens the real screen for the keys, the clipboard, the
run and the secret walk. No test signs in or starts `fs`: `subprocess.run` is
a recorder, and the wizard the lines are held to runs on fakes.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from rich.color import Color
from rich.console import Console
from typer.testing import CliRunner

from conftest import FakeAuthProvider, FakeKeyring, screen_text, tap
from fabricsensei.cli import app, tokens
from fabricsensei.cli import init as wizard
from fabricsensei.cli.screens import connect, host
from fabricsensei.cli.screens import radar as radar_screen
from fabricsensei.cli.screens.brand import HEAD_W
from fabricsensei.core import auth as auth_port
from fabricsensei.core import secrets
from fabricsensei.core.auth import Workspace

runner = CliRunner()

SIZE = (160, 44)
SMALL = (80, 24)
WORDS = ["Name", "Email", "Sign in", "Workspaces", "Done"]
ROWS = ["asks", "default", "flags", "writes", "note"]
SIGN_IN = WORDS.index("Sign in")
STEPS = range(len(connect.STEPS))
FLAGS = ["--name", "--email", "--domain", "--tenant-id", "--watch-all"]
LIT = {
    "Name": {"--name"},
    "Email": {"--email", "--domain", "--tenant-id"},
    "Sign in": set(),
    "Workspaces": {"--watch-all"},
    "Done": set(),
}
RUN = ["fs", "connect", "--no-screen"]

#: The tenant the synthetic OpenID document names. No tenant has it.
FOUND = "22222222-3333-4444-5555-666666666666"
WS_SALES = "5a1e5000-0000-4000-8000-000000000001"

MARK_TOKEN = "TKN7f3c-PLANTED-TOKEN"
MARK_CACHE = "CCH2a9e-PLANTED-CACHE"
MARK_KEYCHAIN = "KCH5d1b-PLANTED-KEYCHAIN"
MARK_OUTPUT = "OUT3e6f-PLANTED-OUTPUT"
#: The start of each marker too: a value cut by a narrow cell is still a leak.
STEMS = ("TKN7f3c", "CCH2a9e", "KCH5d1b", "OUT3e6f", "PLANTED")

#: Where the middle sits on a 160-column screen: after the 2-cell gutter and
#: the 32-cell left column, up to the 44-cell pane and its 2-cell gutter.
MIDDLE = slice(34, 114)


def sgr(colour: str) -> str:
    """The 24-bit foreground parameters of one colour, as a terminal gets them."""
    red, green, blue = Color.parse(colour).get_truecolor()
    return f"38;2;{red};{green};{blue}"


def drawn(renderable, width: int = 100) -> list[str]:
    """A drawing as the lines a terminal shows."""
    console = Console(width=width, record=True, file=io.StringIO())
    console.print(renderable)
    return console.export_text().splitlines()


def style_at(text, word: str) -> str:
    """The style a word of a `Text` is drawn in."""
    start = text.plain.index(word)
    return next(
        str(span.style) for span in text.spans if span.start <= start < span.end
    )


# -- the fakes ----------------------------------------------------------


class Ran(list):
    """The `fs` commands the screen started, and how each was started."""

    def __init__(self) -> None:
        super().__init__()
        self.how: list[dict] = []
        #: What the commands wrote on the streams the screen left to them.
        self.terminal: list[str] = []


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> Ran:
    """Every `fs` the screen starts, recorded instead of started.

    The fake writes a marker on each stream the screen did not take, as the
    wizard writes its prompts. The terminal gets it. The screen must not.
    """
    seen = Ran()

    def record(argv, **kw):
        seen.append(list(argv))
        seen.how.append(kw)
        for stream in ("stdout", "stderr"):
            if kw.get(stream) is None and not kw.get("capture_output"):
                seen.terminal.append(MARK_OUTPUT)
        return SimpleNamespace(returncode=0, stdout=MARK_OUTPUT, stderr=MARK_OUTPUT)

    monkeypatch.setattr(radar_screen, "fs_command", lambda: ["fs"])
    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(builtins, "input", lambda *_: "")
    return seen


@pytest.fixture
def copied(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The fake clipboard: every text the screen copied."""
    from textual.app import App

    texts: list[str] = []
    monkeypatch.setattr(App, "copy_to_clipboard", lambda _, text: texts.append(text))
    return texts


@contextlib.asynccontextmanager
async def opened(size: tuple[int, int] = SIZE, *, suspends: bool = True) -> Iterator:
    """The Connect screen, as `fs connect` opens it."""
    screen_app = host.ScreenApp(host.SCREENS["connect"])
    if suspends:
        screen_app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
    async with screen_app.run_test(size=size) as pilot:
        await pilot.pause()
        yield pilot


async def press(pilot, *keys: str) -> None:
    for key in keys:
        await pilot.press(key)
    await pilot.pause()


def above_footer(text: str) -> str:
    """The row over the footer: the hint line. The footer wraps to two rows
    on a narrow terminal (#274), so it is found by its keys, not counted."""
    lines = text.splitlines()
    n = len(lines) - 1
    parts = (*connect.KEY_PARTS, connect.RUN_NOTE)
    while n > 0 and any(part in lines[n] for part in parts):
        n -= 1
    return lines[n]


def hint(pilot) -> str:
    return above_footer(screen_text(pilot.app))


def parts(pilot) -> tuple[connect.StepList, connect.StepPane]:
    screen = pilot.app.screen
    return screen.query_one(connect.StepList), screen.query_one(connect.StepPane)


# -- the steps, drawn with no pilot ---------------------------------------


def test_every_step_is_five_pinned_rows_in_one_frame() -> None:
    assert [step.word for step in connect.STEPS] == WORDS
    assert connect.ASKING == wizard.STEPS, "the wizard counts the same steps"
    for step in STEPS:
        assert [label for label, _ in connect.sheet(step)] == ROWS, step
        lines = drawn(connect.step_view(step))
        assert [line.split()[0] for line in lines[2:7]] == ROWS, step
        assert lines[8].strip() == "what you see", step
        assert len(connect.seen(step).plain.split("\n")) == connect.LINE_ROWS, step
        frame = connect.head(step).plain.splitlines()
        assert len(frame) == len(connect.head(0).plain.splitlines()), step
        assert {len(line) for line in frame} == {HEAD_W}, step
        assert "fs · connect" in frame[0], step
        # Only the sign-in step says, in yellow, where the token goes.
        sheet = connect.sheet(step)
        yellow = [label for label, text in sheet if text.style == "yellow"]
        assert yellow == (["writes"] if step == SIGN_IN else []), step
        # A field shows as a placeholder, never as a value.
        for line in connect.STEPS[step].lines:
            assert "{" not in line.shown(), line
    value = dict(connect.sheet(SIGN_IN))["writes"]
    assert "OS keychain" in value.plain and "never shown" in value.plain
    assert tokens.WARN_AMBER == "yellow", "an ANSI name, not a hex value"
    assert value.style == tokens.WARN_AMBER
    assert "  ✓ tenant <tenant id> for <client.example>" in connect.seen(1).plain
    assert "  client domain [<client.example>]: " in connect.seen(1).plain
    # The host opens this screen.
    assert "ConnectScreen" in Path(host.__file__).read_text(encoding="utf-8")
    assert isinstance(host.SCREENS["connect"](), connect.ConnectScreen)
    assert connect.ConnectScreen.__module__ == "fabricsensei.cli.screens.connect"


def test_the_command_is_the_whole_wizard_in_flag_form() -> None:
    plain = connect.command_text(0).plain
    assert plain.splitlines()[0] == "fs connect \\"
    assert re.findall(r"--[a-z-]+", plain) == FLAGS
    assert "init" not in plain
    # Teal, not teal-light: the pale shade cannot be read on a light
    # terminal (#274).
    assert (connect.LIT, connect.UNLIT) == (f"bold {tokens.TEAL}", "dim")
    for step in STEPS:
        text = connect.command_text(step)
        assert text.plain == plain, "only the lit style changes"
        for flag in FLAGS:
            lit = flag in LIT[WORDS[step]]
            want = connect.LIT if lit else connect.UNLIT
            assert style_at(text, flag) == want, (step, flag)
    # A flag the wizard drops or renames fails here.
    command = typer.main.get_command(app).commands["connect"]  # type: ignore[attr-defined]
    options = {opt for param in command.params for opt in param.opts}
    shown = {flag for flag, _ in connect.COMMAND}
    shown |= {flag for step in connect.STEPS for flag in step.flags}
    assert shown <= options
    assert [flag for flag, _ in connect.COMMAND] == FLAGS
    assert connect.STEPS[SIGN_IN].default == wizard.DEFAULT_AUTH_FLOW
    # Run: one way out to the shell for every screen, not a second one.
    source = Path(connect.__file__).read_text(encoding="utf-8")
    assert "clients.run_in_shell(" in source
    assert 'clients.command("connect")' in source
    for word in ("subprocess", "suspend", "os.system", "shell=True"):
        assert word not in source, word
    assert connect.clients.command("connect") == ["connect", "--no-screen"]


def test_the_lines_on_the_screen_are_the_lines_the_wizard_prints(
    estate_client, openid_lookup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real wizard of `cli/init.py`, run once on fakes, asking everything."""
    provider = FakeAuthProvider(
        account="ops@home.example", workspaces=[Workspace(id=WS_SALES, name="Sales")]
    )
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: provider)
    result = runner.invoke(
        app,
        ["connect", "--no-screen"],
        input="gamma\nops@home.example\n\n\n",
        env={"COLUMNS": "200"},
    )
    assert result.exit_code == 0, result.output
    values = {
        "name": "gamma", "domain": "home.example", "tenant": FOUND,
        "account": provider.account, "workspace": "Sales", "id": WS_SALES,
        "linked": "1", "watched": "1",
    }  # fmt: skip
    assert set(values) == set(connect.SHOWN), "every field is filled"
    #: What each described line stands for in this run.
    described = {
        "  <the sign-in line of the flow>": f"  {provider.prompts[0]}",
        "<blip for the new client>": "B L I P",
    }
    # Forward: each "what you see" line, with the answers of the run in its
    # fields, is in the output, in the order of the screen.
    known, at = [], 0
    for step in connect.STEPS:
        for line in step.lines:
            want = line.text.format(**values) if line.wizard else described[line.text]
            found = result.output.find(want, at)
            assert found >= 0, f"{step.word}: the wizard did not print {want!r}"
            at = found + len(want)
            known.append(want)
    # Backward: the wizard prints nothing before Blip that the screen does not
    # show. A new prompt or a new line in `cli/init.py` fails here.
    before_blip = result.output.split("╭─")[0]
    assert "saved" in before_blip, "the control: the wizard ran to its end"
    unknown = [
        line
        for line in before_blip.splitlines()
        if line.strip() and not any(line.startswith(want) for want in known)
    ]
    assert unknown == []


# -- the real screen ------------------------------------------------------


async def test_the_list_moves_and_nothing_else_does_on_the_real_screen() -> None:
    """The composed screen at 160x44, not the middle drawn alone: a line that
    wraps in the real middle pushes every row under it down, and shows here."""
    light = sgr(tokens.TEAL)
    async with opened() as pilot:
        steps, _ = parts(pilot)
        assert steps.has_focus
        rows, firsts, floors, heights = [], [], [], []
        for step in STEPS:
            assert pilot.app.screen.step == step
            text = screen_text(pilot.app)
            styled = screen_text(pilot.app, styles=True).splitlines()
            for label in ("1  Name", "2  Email", "3  Sign in", "4  Workspaces", "Done"):
                assert label in text, (step, label)
            whole = text.splitlines()
            middle = [line[MIDDLE].strip() for line in whole]
            at = {
                word: next(n for n, line in enumerate(middle) if line.startswith(word))
                for word in (*ROWS, "what you see")
            }
            rows.append(at)
            first = at["what you see"] + 1
            shown = middle[first : first + connect.LINE_ROWS]
            wanted = [line.shown().strip() for line in connect.STEPS[step].lines]
            # Each line the step shows is one screen row, in order, not wrapped.
            assert shown[: len(wanted)] == wanted, WORDS[step]
            assert not any(shown[len(wanted) :]), "the rest of the block is blank"
            firsts.append(first)
            floors.append(next(n for n, line in enumerate(whole) if "╰" in line))
            heights.append(len(whole))

            # The command in the pane (the middle names the flags too, unlit).
            assert "no flags = it asks" in text
            pane = "\n".join(line.rpartition("│")[2] for line in styled)
            for flag in FLAGS:
                # The codes that open the run of text the flag starts.
                codes = re.search(r"\x1b\[([0-9;]*)m" + re.escape(flag), pane)
                assert codes, f"{flag} is on the screen"
                params = codes.group(1).split(";")
                lit = light in codes.group(1) and "1" in params
                assert lit == (flag in LIT[WORDS[step]]), (WORDS[step], flag)
                assert lit or "2" in params, f"{flag} is dim"

            if step == SIGN_IN:
                # An ANSI name reaches the terminal as the name (#274): the
                # terminal's own theme gives it its shade.
                line = next(line for line in styled if "never shown" in line)
                before = line.split("the token")[0]
                assert before.rpartition("\x1b[")[2].startswith("33;")
                asks = next(line for line in styled if "follow the sign-in" in line)
                assert "\x1b[33;" not in asks, "only that row is yellow"
            # The real driver once. After it the same key, posted to the app.
            await (press if step == 0 else tap)(pilot, "down")
        assert pilot.app.screen.step == 0, "the list wraps"
    assert all(at == rows[0] for at in rows), rows
    # The five rows are five neighbouring screen rows: none of them wrapped.
    top = rows[0]["asks"]
    assert [rows[0][word] for word in ROWS] == list(range(top, top + 5))
    assert rows[0]["what you see"] == rows[0]["note"] + 2
    assert len(set(firsts)) == len(set(floors)) == len(set(heights)) == 1


async def test_copy_run_and_esc_from_the_keys(ran, copied: list[str]) -> None:
    async with opened() as pilot:
        steps, pane = parts(pilot)
        await tap(pilot, "down", "c")  # from the list
        await tap(pilot, "right", "c")  # from the pane
        # The pane opens on its first action. `⏎` there copies and runs nothing.
        assert pane.has_focus
        assert connect.ACTIONS[pane.k][2] == "copy" and pane.k == 0
        await tap(pilot, "enter")
        assert len(copied) == 3 and len(set(copied)) == 1 and ran == []
        text = copied[0]
        assert text == connect.command_text(1).plain
        assert text.startswith("fs connect \\\n  --name <name> \\\n")
        on_screen = screen_text(pilot.app)
        for line in text.splitlines():
            assert line.strip() in on_screen, line
        assert "copied" in hint(pilot)
        assert "fill them before you run it" in hint(pilot)

        await tap(pilot, "down", "enter")  # Run is the second action
        assert connect.ACTIONS[pane.k][2] == "run"
        # The hidden flag: bare `fs connect` is this screen. Never the old name.
        assert ran == [RUN]
        # An argument list, no shell, and the terminal left to the command.
        assert ran.how == [{"check": False}]
        assert pilot.app.return_code is None, "the screen is still up"
        assert "ran fs connect" in hint(pilot)
        assert "--no-screen" not in hint(pilot), "the hidden flag is not named"

        # `esc` steps back from the pane, and then leaves.
        await tap(pilot, "escape")
        assert steps.has_focus and pilot.app.return_code is None
        await tap(pilot, "escape")
        assert pilot.app.return_code == 0


async def test_copy_says_copied_only_when_the_system_clipboard_took_it(
    monkeypatch: pytest.MonkeyPatch, system_clipboard: list[str]
) -> None:
    """#184: OSC 52 alone is no proof, and no copy at all says so."""
    from fabricsensei.cli.screens import clipboard

    async with opened() as pilot:
        await tap(pilot, "down", "c")
        assert system_clipboard == [connect.command_text(1).plain]
        assert "› copied fs connect" in hint(pilot)
        monkeypatch.setattr(clipboard, "system_copy", lambda text: False)
        await tap(pilot, "c")
        assert "sent to the terminal clipboard · paste to check" in hint(pilot)
        assert "copied" not in hint(pilot)
        monkeypatch.setattr(clipboard, "osc52", lambda app, text: False)
        await tap(pilot, "c")
        assert "could not copy" in hint(pilot)


async def test_a_run_that_stops_or_cannot_start_keeps_the_screen_up(
    ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_, **__):
        raise KeyboardInterrupt

    def missing(argv, **_):
        raise FileNotFoundError(f"no such file {MARK_OUTPUT}")

    async with opened() as pilot:
        steps, pane = parts(pilot)
        await tap(pilot, "enter")  # into the pane
        assert pane.has_focus
        await tap(pilot, "down")  # Run

        async def run_it() -> str:
            await tap(pilot, "enter")
            return hint(pilot)

        # ctrl-c at the back prompt is the same as `⏎`: nothing was stopped.
        monkeypatch.setattr(builtins, "input", interrupted)
        line = await run_it()
        assert ran == [RUN]
        assert "ran fs connect" in line and "stopped" not in line
        # ctrl-c in the wizard stops it, not the screen.
        monkeypatch.setattr(subprocess, "run", interrupted)
        assert "fs connect was stopped" in await run_it()
        monkeypatch.setattr(subprocess, "run", missing)
        assert "fs connect could not start" in await run_it()
        assert "PLANTED" not in screen_text(pilot.app)
        # The headless driver cannot leave the screen, like a few terminals.
        del pilot.app.suspend  # the driver's own answer, not the test's
        monkeypatch.setattr(subprocess, "run", lambda *_, **__: ran.append("ran"))
        line = await run_it()
        assert ran == [RUN], "nothing was started"
        assert "this terminal cannot leave the screen" in line
        assert "run fs connect in the shell" in line
        assert pilot.app.return_code is None
        await tap(pilot, "left")
        assert steps.has_focus


# -- no secret on the screen --------------------------------------------


@pytest.mark.parametrize("size", [SIZE, (80, 24)])
async def test_no_secret_is_ever_on_the_screen(
    fake_keyring: FakeKeyring,
    ran,
    copied: list[str],
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    """The marker test: a marker in the token the backend returns, in the
    cache entry and in the keychain value. Every step is rendered with the
    focus on the list and on the pane, then after Copy and after Run, whose
    fake child prints a marker on both streams. At 80x24 too."""
    backend = FakeAuthProvider(token=MARK_TOKEN)
    backend.cache_blob = MARK_CACHE
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: backend)
    secrets.store_token("0123456789abcdef0123456789abcdef", MARK_KEYCHAIN)
    secrets.store_cache("0123456789abcdef0123456789abcdef", MARK_CACHE)
    secrets.store_token("fedcba9876543210fedcba9876543210", MARK_TOKEN)
    assert {MARK_TOKEN, MARK_CACHE, MARK_KEYCHAIN} == set(fake_keyring.store.values())
    writes = dict(fake_keyring.calls)

    frames: list[str] = []
    async with opened(size) as pilot:

        async def look(*keys: str) -> None:
            await tap(pilot, *keys)
            frames.append(screen_text(pilot.app))

        await look()
        await look("right")  # the pane opens on Copy command
        await look("enter")  # the pick copies
        await look("down")  # the cursor stays on Run from here on
        await look("left")
        for n, _ in enumerate(STEPS):
            await look("right")  # the pane
            await look("c")
            await look("enter")  # Run: the child prints its markers
            await look("left")
            await look("c")
            if n < len(STEPS) - 1:  # a narrow list stops at its end (#303)
                await look("down")
    assert len(frames) == 5 + 6 * len(STEPS) - 1
    # The control: every key was drawn before its look.
    assert all(a != b for a, b in zip(frames, frames[1:], strict=False))
    said = [above_footer(text) for text in frames]
    assert sum("ran fs connect" in line for line in said) == len(STEPS)
    assert sum("copied" in line for line in said) == 2 + 2 * len(STEPS)
    assert len(ran) == len(STEPS), "the control: Run ran in every step"
    assert ran.terminal == [MARK_OUTPUT] * 2 * len(STEPS), "and wrote its markers"
    assert len(copied) == 1 + 2 * len(STEPS)
    if size == SIZE:  # at 80 columns the layout has no room for the middle
        assert any("never shown" in frame for frame in frames), "the control"
    for text in (*frames, *copied):
        for stem in STEMS:
            assert stem not in text
    # The screen read nothing: no keychain entry, no session.
    assert fake_keyring.calls == writes
    assert backend.calls == [] and backend.silent_calls == []
