"""The start screen (#138): `fs` on a terminal (ADR 0003 §3).

- Bare `fs` opens the start screen for a person, prints the help without a
  terminal, and prints the command list under `--json`. All three exit 0.
- The numbers are the newest snapshot: zero tenant calls, no keychain value,
  and a dash for anything that will not read.
- Each menu entry opens the real screen or runs the real print command.
- The pill setting, the version, the pass colour, and the deleted prototype.

The screen tests drive Textual's pilot with the title's clock off, so no test
waits on real time: `tick()` moves the sweep by hand.
"""

from __future__ import annotations

import builtins
import contextlib
import json
import shutil
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
import yaml
from rich.cells import cell_len
from rich.text import Text
from typer.testing import CliRunner

import fabricsensei
from conftest import FIXTURE_TOKEN, has_banner, screen_text, settle, tap
from fabricsensei.cli import app, doctor, render, tokens
from fabricsensei.cli.screens import auth as auth_screen
from fabricsensei.cli.screens import blip, brand, clients, connect, host, logs, start
from fabricsensei.cli.screens import radar as radar_screen
from fabricsensei.core import demo
from fabricsensei.core import sweep as sweep_port
from fabricsensei.core.profiles import PILL_ROUNDED, PILL_SQUARE, RENAMED, ProfileStore
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import FabricClient

runner = CliRunner()

ROOT = Path(__file__).parents[1]
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
SIZE = (160, 44)
KPI = "3 clients   │   7 workspaces   │   86% healthy"
WRONG = "FS_PROFILE: no profile named 'nope'"

#: The visible commands, by name. Pinned: an agent reads this list.
COMMANDS = [
    "access",  # #156
    "auth", "blip", "cancel", "clients", "connect", "deploy", "git", "logs",
    "params", "pipeline", "radar", "rebind", "refresh",
    "repo",  # #275
    "reset", "run",
    "schedule", "selftest", "show", "sql-sync",
    "takeover",  # #155
    "version", "why", "ws",
]  # fmt: skip
MAIN = ["Radar", "Blip", "Logs", "Settings", "Help", "Quit"]
SUB = ["Clients", "Connect", "Auth", "Selftest", "Back"]

SOME = start.Numbers("3", "7", "86%", bad_share=0.14, empty=False)


def run(*args: str, **env: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200", **env})


def fill(config_home: Path) -> Path:
    """Put the fixture profiles in the throwaway config dir."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    return config_home / "profiles.yml"


@pytest.fixture
def home(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fill(config_home)
    monkeypatch.chdir(config_home)
    return config_home


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A terminal on both ends, and each start-screen launch, recorded by the
    warning it was given."""
    seen: list[str] = []
    monkeypatch.setattr(host, "terminal", lambda: True)
    monkeypatch.setattr(start, "run", lambda warning="": seen.append(warning))
    return seen


def started(numbers: start.Numbers | None = SOME, **kw) -> start.StartApp:
    """The start screen with its numbers pinned and the title's clock off."""
    return start.StartApp(start.StartScreen(numbers, sweep=False, **kw))


def menu(pilot) -> start.Menu:
    return pilot.app.screen.query_one(start.Menu)


async def pick(pilot, word: str, **kw) -> None:
    """Put the cursor on one entry of the menu, then `⏎`."""
    words = MAIN if word in MAIN else SUB
    menu(pilot).show(start.MAIN if word in MAIN else start.SUB, words.index(word))
    await tap(pilot, "enter", **kw)


async def back_to_the_menu(pilot, **kw) -> None:
    for _ in range(5):
        if isinstance(pilot.app.screen, start.StartScreen):
            return
        await tap(pilot, "escape", **kw)
    assert isinstance(pilot.app.screen, start.StartScreen)


def styles_at(text, word: str) -> list[str]:
    at = text.plain.index(word)
    return [str(span.style) for span in text.spans if span.start <= at < span.end]


def fill_the_snapshot(open_client=None) -> None:
    """Load every space of every fixture profile, so a snapshot is there."""
    profiles = list(ProfileStore.load().profiles.values())
    shell = radar_screen.skeleton(profiles)
    for ci, profile in enumerate(profiles):
        for space in shell.clients[ci].spaces:
            radar_screen.load_space(profile, space, cached_only=False)


# -- bare fs ------------------------------------------------------------


def test_bare_fs_on_a_terminal_opens_the_start_screen(
    home: Path, opened: list[str]
) -> None:
    result = run()
    assert result.exit_code == 0, result.output
    assert opened == [""]
    assert result.output == "", "no banner, no board: the screen is the output"
    # A wrong `FS_PROFILE` is said on the screen. It does not close the door.
    assert run(FS_PROFILE="nope").exit_code == 0
    assert opened == ["", WRONG]
    # A person who typed a flag did not type the bare command (ADR 0004 §7).
    for flag in (("--fresh",), ("--profile", "acme")):
        result = run(*flag)
        assert result.exit_code == 0, (flag, result.output)
        assert "Usage" in result.output, flag
    # `{"commands": [{"name", "summary"}]}`: an agent never lands in a screen.
    result = run("--json")
    assert result.exit_code == 0, result.output
    assert len(opened) == 2
    payload = json.loads(result.stdout)
    assert list(payload) == ["commands", "schema_version"]
    assert [entry["name"] for entry in payload["commands"]] == COMMANDS
    for entry in payload["commands"]:
        assert set(entry) == {"name", "summary"}
        assert entry["summary"] and "\n" not in entry["summary"], entry
    summaries = {entry["name"]: entry["summary"] for entry in payload["commands"]}
    assert summaries["version"] == "Print the FabricSensei version."
    # Every registered command, and no old name (they are not registered).
    registered = typer.main.get_command(app).commands  # type: ignore[attr-defined]
    assert set(COMMANDS) == set(registered)
    assert not set(COMMANDS) & set(RENAMED)


def test_bare_fs_without_a_terminal_prints_the_help(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = run()
    assert result.exit_code == 0, result.output
    assert "Usage" in result.output and "radar" in result.output
    assert not has_banner(result.output)
    assert result.output.rstrip() == run("--help").output.rstrip()
    # A wrong `FS_PROFILE` is said under the help, on stderr.
    result = run(FS_PROFILE="nope")
    assert result.exit_code == 0, result.output
    assert "Usage" in result.stdout
    assert WRONG in result.stderr
    assert "nope" not in result.stdout, "stdout is the help and nothing else"
    # Typed, it is still an error. And every command still refuses the variable.
    result = run("--profile", "nope")
    assert result.exit_code == 2 and "nope" in result.output
    assert run("blip", FS_PROFILE="nope").exit_code == 2
    # The real `host.terminal()`: a pipe on either end is not a terminal.
    for stdin, stdout in ((True, True), (False, True), (True, False), (False, False)):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda v=stdin: v))
        monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda v=stdout: v))
        assert host.terminal() is (stdin and stdout), (stdin, stdout)


def test_a_config_that_will_not_load_closes_no_door(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selftest is on the menu, so a broken config must not close the door."""
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_text(": : not yaml : [\n")
    assert run().exit_code == 0
    assert json.loads(run("--json").stdout)["commands"]
    assert run("blip").exit_code == 2, "every other command still refuses"
    # The field is named under the help and on the screen, never the value.
    (config_home / "profiles.yml").write_text("profiles: [token-like-value]\n")
    result = run()
    assert result.exit_code == 0
    assert "profiles" in result.stderr and "token-like-value" not in result.output
    seen: list[str] = []
    monkeypatch.setattr(host, "terminal", lambda: True)
    monkeypatch.setattr(start, "run", lambda warning="": seen.append(warning))
    result = run()
    assert result.exit_code == 0, result.output
    assert len(seen) == 1 and "profiles" in seen[0]
    assert "token-like-value" not in seen[0]


# -- the version, the frame ---------------------------------------------


def test_the_version_is_the_wave_version_in_both_files_and_in_the_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert fabricsensei.__version__ == project["project"]["version"] == "1.0.0"
    lid = start.frame(start.BLANK).plain.splitlines()[0]
    assert f"fs · v{fabricsensei.__version__} " in lid
    monkeypatch.setattr(start, "__version__", "9.8.7")
    assert "fs · v9.8.7 " in start.frame(start.BLANK).plain.splitlines()[0]


def test_the_frame_holds_the_title_the_mark_and_the_kpi_row() -> None:
    drawn = start.frame(SOME)
    lines = drawn.plain.splitlines()
    assert {cell_len(line) for line in lines} == {start.FRAME_W}, "one width"
    assert brand.TITLE in lines[2]
    assert KPI in lines[-3]
    for row in brand.LOGO.splitlines():
        assert row.rstrip() in drawn.plain
    # The braille mark is never bold.
    for span in drawn.spans:
        text = drawn.plain[span.start : span.end]
        if any("⠀" <= char <= "⣿" for char in text):
            assert "bold" not in str(span.style)
    # The KPI labels sit back: dim text in the terminal's own colour (#274).
    assert tokens.KPI_LABEL == "dim"
    row = start.kpi_row(SOME)
    for label in ("clients", "workspaces", "healthy"):
        assert styles_at(row, label) == [tokens.KPI_LABEL]
    assert styles_at(row, "86%") == [f"bold {tokens.TEAL}"]


def test_the_floor_is_the_health_meter() -> None:
    def floor(numbers: start.Numbers) -> dict[str, int]:
        drawn = start.frame(numbers)
        at = drawn.plain.rindex("\n") + 1
        counts: dict[str, int] = {}
        for span in drawn.spans:
            if span.start > at and "━" in drawn.plain[span.start : span.end]:
                counts[str(span.style)] = span.end - span.start
        return counts

    inner = start.FRAME_W - 2
    assert floor(SOME) == {tokens.TEAL: inner - 8, tokens.KPI_BAD: 8}
    # One failure in a thousand still shows one red cell.
    one = start.Numbers("1", "1", "100%", bad_share=0.001, empty=False)
    assert floor(one)[tokens.KPI_BAD] == 1
    # Nothing to measure: a plain edge, no teal and no red.
    assert floor(start.BLANK) == {tokens.EDGE: inner}


def test_the_title_sweep_is_a_function_of_the_tick() -> None:
    """One sweep, then a pause, then the same sweep again."""
    lit = [start.sweep_at(tick) for tick in range(2 * start.SWEEP_PERIOD)]
    assert lit[: start.SWEEP_PERIOD] == lit[start.SWEEP_PERIOD :]
    shown = [column for column in lit[: start.SWEEP_PERIOD] if column is not None]
    assert shown == sorted(shown) and shown[0] < 0 and shown[-1] >= len(brand.TITLE)
    assert lit.count(None) >= 2 * start.SWEEP_PAUSE, "a pause between sweeps"
    # The band is on the title: the lit frame is not the frame at rest.
    assert start.frame(SOME, 6).spans != start.frame(SOME).spans
    assert start.frame(SOME, 6).plain == start.frame(SOME).plain, "nothing moves"


# -- the numbers --------------------------------------------------------


def test_the_numbers_come_from_the_snapshot_with_no_tenant_call(
    home: Path, estate_client
) -> None:
    """ADR 0004 §6: opening the start screen never starts a check."""
    fill_the_snapshot()
    calls = len(estate_client.requests)
    assert calls > 0, "the control: the snapshot was filled from the recording"
    estate_client.opened.clear()

    numbers = start.read_numbers()
    assert len(estate_client.requests) == calls, "the snapshot, never the tenant"
    assert estate_client.opened and all(o["cached_only"] for o in estate_client.opened)
    assert (numbers.clients, numbers.workspaces) == ("2", "2")
    assert numbers.healthy.endswith("%") and not numbers.empty


def test_reading_the_numbers_sends_nothing_and_reads_no_keychain_value(
    home: Path, fake_keyring
) -> None:
    """The real client, on the real transport: `no_socket` fails this test if
    one request leaves, and the fake keychain counts every read."""
    numbers = start.read_numbers()
    assert (numbers.clients, numbers.workspaces) == ("2", "2")
    assert numbers.healthy == tokens.NONE_DASH and numbers.empty, "no snapshot yet"
    assert fake_keyring.calls == {}


def test_what_will_not_read_is_a_dash(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(numbers: start.Numbers, clients: str) -> bool:
        return (numbers.clients, numbers.healthy, numbers.empty) == (
            clients, tokens.NONE_DASH, True,
        )  # fmt: skip

    assert nothing(start.read_numbers(), "0"), "no config at all counts nothing"
    assert start.read_numbers().workspaces == "0"
    config_home.mkdir(parents=True)
    rows = ["", ": : not yaml : [\n", "profiles: 7\n", "profiles:\n  a: {name: a}\n"]
    for text in rows:
        (config_home / "profiles.yml").write_bytes(text.encode())
        numbers = start.read_numbers()
        if text:
            assert numbers == start.BLANK, text
        else:
            assert numbers.clients == "0", "an empty file is no client, not an error"
        assert "—" in start.frame(numbers).plain, text
    # The config reads and the snapshot does not: the clients are counted.
    fill(config_home)
    (config_home / "fs.db").write_bytes(b"not a database")
    assert nothing(start.read_numbers(), "2"), "a state file that is no database"
    (config_home / "fs.db").unlink()

    def broken(*_, **__):
        raise ValueError("a broken snapshot")

    monkeypatch.setattr(start, "load_space", broken)
    assert nothing(start.read_numbers(), "2")
    assert start.read_numbers().workspaces == "2"


def test_only_the_value_1_shows_the_fictional_fleet(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert demo.FICTIONAL_ENV == "FS_PROTOTYPE_FICTIONAL", "the name it always had"
    assert not demo.wanted()
    assert [client.name for client in demo.FLEET] == [
        "acme", "beta", "globex", "initech",
    ]  # fmt: skip
    for client in demo.FLEET:
        assert client.account.endswith(".invalid"), "a domain that cannot resolve"
    # 15 models and 13 run items: 2 models and 3 run items failed.
    assert len(demo.models()) == 15 and len(demo.items()) == 28
    assert demo.failed() == 5

    monkeypatch.setenv(demo.FICTIONAL_ENV, "1")
    numbers = start.read_numbers()
    assert numbers == start.fleet_numbers()
    assert (numbers.clients, numbers.workspaces, numbers.healthy) == ("4", "7", "76%")
    row = "4 clients  │  7 workspaces  │  76% healthy · 7 unknown"
    assert row in start.frame(numbers).plain
    assert not config_home.exists(), "the fleet reads no file"

    fill(config_home)
    rows = [("", False), (" ", False), ("0", False), ("false", False), ("no", False),
            ("true", False), ("2", False), ("1", True), (" 1 ", True)]  # fmt: skip
    for value, on in rows:
        monkeypatch.setenv(demo.FICTIONAL_ENV, value)
        assert demo.wanted() is on, value
        numbers = start.read_numbers()
        assert (numbers == start.fleet_numbers()) is on, value
        assert (numbers.clients == "2") is not on, "the operator's own two clients"


# -- the menu, with no pilot --------------------------------------------


def test_the_menu_is_the_locked_one() -> None:
    assert [e.word for e in start.MAIN] == MAIN
    assert [e.word for e in start.SUB] == SUB
    # Help prints `fs --help` until the docs are live (ADR 0004 §7).
    assert start.PRINTS["Help"] == ("--help",)
    assert start.hint(start.MAIN[4]).plain.startswith("› fs --help   ")
    assert start.hint(start.MAIN[1]).plain == (
        "› fs blip   one look at the fleet, then back to the shell"
    )
    # The start screen has no shell helper of its own.
    source = Path(start.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in source and "suspend" not in source
    assert start.run_in_shell is clients.run_in_shell
    # Exit 1 as findings is asked for at the call site. Nobody else gets it.
    plain = clients.ended(["auth", "login", "acme"], 1, quiet=False)
    assert plain.plain == "› ⚠ fs auth login acme ended with exit code 1"
    assert str(plain.style) == tokens.WARN_AMBER
    asked = clients.ended(["selftest"], 1, quiet=False, findings=True)
    assert asked.plain == "› ran fs selftest · findings"
    assert clients.ended(["selftest"], None, quiet=False, findings=True).plain == (
        "› ⚠ fs selftest could not start"
    )
    source = Path(clients.__file__).read_text(encoding="utf-8")
    source += Path(connect.__file__).read_text(encoding="utf-8")
    assert "findings=True" not in source, "only the start screen asks for it"


# -- the screen ---------------------------------------------------------


async def test_the_start_screen_draws_moves_and_opens_settings_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with started().run_test(size=SIZE) as pilot:
        await pilot.pause()
        screen, widget = pilot.app.screen, menu(pilot)
        assert isinstance(screen, start.StartScreen)
        assert widget.has_focus
        text = screen_text(pilot.app)
        lines = text.splitlines()
        assert brand.TITLE in text
        assert KPI in text
        at = [next(n for n, line in enumerate(lines) if w in line) for w in MAIN]
        assert at == sorted(at), "the menu, top to bottom"
        assert "› fs radar   live view of every client" in lines[at[-1] + 2]
        assert start.KEYS in lines[-1]
        # Centred: the frame has the same room on both sides.
        lid = next(line for line in lines if "╭" in line)
        left = cell_len(lid) - cell_len(lid.lstrip())
        assert abs(left - (SIZE[0] - start.FRAME_W) // 2) <= 1

        # The command line follows the cursor, and the cursor wraps. These
        # keys go through the real driver.
        await pilot.press("down")
        await pilot.pause()
        assert widget.entry.word == "Blip"
        assert "› fs blip   one look at the fleet" in screen_text(pilot.app)
        await tap(pilot, "k", "k")
        assert widget.entry.word == "Quit"
        await tap(pilot, "j")
        assert widget.entry.word == "Radar"

        # Settings opens its submenu in place.
        before = (widget.region.y, widget.region.height)
        await tap(pilot, "down", "down", "down", "enter")
        assert pilot.app.screen is screen, "in place"
        assert [e.word for e in widget.items] == SUB
        assert (widget.region.y, widget.region.height) == before, "nothing moves"
        assert "Settings" in screen_text(pilot.app)
        # `esc` and Back both return to the menu, with the cursor on Settings.
        await tap(pilot, "escape")
        assert widget.items is start.MAIN and widget.entry.word == "Settings"
        await tap(pilot, "enter", "up", "enter")
        assert widget.items is start.MAIN and widget.entry.word == "Settings"
        # On the main menu `esc` does nothing: `q` and Quit leave.
        await tap(pilot, "escape")
        assert pilot.app.return_code is None

        # The title sweeps on a tick, and only redraws on a change.
        assert screen._ticks == 0, "the clock is off: no test waits on real time"
        drawn: list[int | None] = []
        monkeypatch.setattr(screen, "_draw_frame", lambda: drawn.append(screen._lit))
        for _ in range(start.SWEEP_PERIOD):
            screen.tick()
        lit = [column for column in drawn if column is not None]
        assert lit == list(range(-2, len(brand.TITLE) + 2)), "one sweep"
        assert drawn.count(None) == 1, "then one redraw at rest, not sixty"

        await tap(pilot, "q")
        assert pilot.app.return_code == 0


async def test_every_entry_opens_the_real_screen_and_esc_comes_back(
    home: Path,
) -> None:
    store = ProfileStore.load()
    store.radar_interval = 45
    store.save()
    kinds = {
        "Logs": logs.LogsScreen,
        "Clients": clients.ClientsScreen,
        "Connect": connect.ConnectScreen,
        "Auth": auth_screen.AuthScreen,
    }
    async with started().run_test(size=SIZE) as pilot:
        await pilot.pause()
        # Radar opens on every client at the set speed, and both screens obey
        # the pill.
        for shape in (PILL_ROUNDED, PILL_SQUARE):
            rounded = shape == PILL_ROUNDED
            brand.use_pill(shape)
            menu(pilot).show(start.MAIN)
            await settle(pilot)
            assert (brand.CAPS[0] in screen_text(pilot.app)) is rounded
            await tap(pilot, "enter")
            screen = pilot.app.screen
            assert type(screen) is radar_screen.RadarScreen
            assert [p.name for p in screen.profiles] == ["acme", "beta"]
            assert screen.every.total_seconds() == 45 * 60
            await tap(pilot, "escape")  # esc from the table: the scope list, not out
            assert pilot.app.screen is screen
            assert screen.query_one(radar_screen.ScopeList).has_focus
            text = screen_text(pilot.app)
            assert "All clients" in text
            assert (brand.CAPS[0] in text) is rounded
            await back_to_the_menu(pilot)
        for word, kind in kinds.items():
            if word in SUB:
                await pick(pilot, "Settings")
            await pick(pilot, word)
            assert type(pilot.app.screen) is kind, word
            assert kind.__module__.startswith("fabricsensei.cli.screens."), word
            await back_to_the_menu(pilot)
            assert pilot.app.return_code is None, "esc goes back to the menu"
            assert menu(pilot).has_focus, word

        # A config that breaks later keeps the menu up.
        (home / "profiles.yml").write_text("profiles: [token-like-value]\n")
        await pick(pilot, "Radar")
        screen = pilot.app.screen
        assert isinstance(screen, start.StartScreen)
        assert tokens.GLYPH_WARN in screen.note.plain
        assert "token-like-value" not in screen_text(pilot.app)


async def test_a_print_entry_runs_the_real_command_in_the_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through `run_in_shell`, the one way a screen hands over the terminal."""
    ran: list = []

    def fake(_, words, *, back, findings):
        assert findings, "exit 1 is an answer for a print entry"
        ran.append((tuple(words), back))
        return Text("› ran it"), True

    menu_app = started()
    async with menu_app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        screen = pilot.app.screen
        with monkeypatch.context() as patch:
            patch.setattr(start, "run_in_shell", fake)
            for word, args in [
                ("Blip", ("blip",)),
                ("Selftest", ("selftest",)),
                ("Help", ("--help",)),
            ]:
                ran.clear()
                await pick(pilot, word)
                assert ran == [(args, start.NAME)]
                assert pilot.app.screen is screen, "and comes back"
                assert screen.note.plain == "› ran it"
                # The line goes when the cursor moves on.
                await tap(pilot, "down")
                assert screen.note.plain == "", args
        assert start.run_in_shell is clients.run_in_shell, "the real one from here"

        # Exit 1 is Blip's answer when a refresh failed (ADR 0001 §4). It is
        # not a crash, so the menu does not draw it as one.
        codes: list[int] = []
        ran.clear()

        def child(argv, **_):
            ran.append(list(argv))
            return SimpleNamespace(returncode=codes[-1])

        monkeypatch.setattr(radar_screen, "fs_command", lambda: ["fs"])
        monkeypatch.setattr(clients.subprocess, "run", child)
        monkeypatch.setattr(builtins, "input", lambda *_: "")
        monkeypatch.setattr(menu_app, "suspend", contextlib.nullcontext)
        for code, line, warns in [
            (0, "› ran fs blip", False),
            (1, "› ran fs blip · findings", False),
            (2, "› ⚠ fs blip ended with exit code 2", True),
        ]:
            codes.append(code)
            await pick(pilot, "Blip")
            assert ran == [["fs", "blip"]] * len(codes)
            note = screen.note
            assert note.plain == line
            assert (tokens.GLYPH_WARN in note.plain) is warns, code
            drawn_in = [str(note.style), *(str(span.style) for span in note.spans)]
            assert any(tokens.WARN_AMBER in s for s in drawn_in) is warns, code

        await pick(pilot, "Quit")
        assert pilot.app.return_code == 0


async def test_the_app_as_fs_runs_it_and_the_lines_under_the_menu(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pinned numbers and the title's clock on, as `start.run()` builds it.
    Then the other ways the screen is built, each one pushed on that app."""

    @contextlib.asynccontextmanager
    async def shown(screen: start.StartScreen):
        await pilot.app.push_screen(screen)
        await settle(pilot)
        yield screen
        await pilot.app.pop_screen()
        await settle(pilot)

    async with start.StartApp(warning="look here").run_test(size=SIZE) as pilot:
        await settle(pilot)
        first = pilot.app.screen
        assert isinstance(first, start.StartScreen)
        assert (first.numbers.clients, first.numbers.workspaces) == ("2", "2")
        assert "look here" in first.note.plain
        assert first.sweep_timer is not None, "the clock is on"
        # Numbers that changed are drawn when they are read again.
        with monkeypatch.context() as patch:
            patch.setattr(start, "read_numbers", start.fleet_numbers)
            first.read()
            await settle(pilot)
        assert first.numbers == start.fleet_numbers()
        assert "4 clients" in screen_text(pilot.app)

        # The config warning stays under the command line.
        warning = "the config file is not valid YAML"
        async with shown(start.StartScreen(start.BLANK, sweep=False, warning=warning)):
            await tap(pilot, "down", "down")
            text = screen_text(pilot.app)
            assert f"⚠ {warning}" in text
            assert "— clients   │   — workspaces   │   — healthy" in text

        # The screen says when its numbers are fictional.
        for value in ("1", "0"):
            monkeypatch.setenv(demo.FICTIONAL_ENV, value)
            on = value == "1"
            async with shown(start.StartScreen(sweep=False)) as screen:
                await tap(pilot, "down")
                text = screen_text(pilot.app)
                assert ("fictional fleet · not your data" in text) is on
                assert ("4 clients" in text) is on
                assert ("2 clients" in text) is not on
                if on:
                    note = screen.note
                    assert note.plain == "› fictional fleet · not your data"
                    assert tokens.TEAL not in " ".join(str(s.style) for s in note.spans)
                    assert tokens.TEAL_LIGHT not in str(note.spans[0].style)
        # The fictional notice and a config warning both show.
        monkeypatch.setenv(demo.FICTIONAL_ENV, "1")
        both = start.StartScreen(SOME, sweep=False, warning=warning)
        async with shown(both) as screen:
            assert start.FICTIONAL in screen.note.plain
            assert "⚠ the config file" in screen.note.plain

        # The title has no clock under `NO_COLOR`.
        for plain in (True, False):
            if plain:
                monkeypatch.setenv("NO_COLOR", "1")
            else:
                monkeypatch.delenv("NO_COLOR")
            async with shown(start.StartScreen(SOME)) as screen:
                assert (screen.sweep_timer is None) is plain
                if plain:
                    assert screen._ticks == 0


async def test_the_real_client_on_a_filled_snapshot_sends_nothing(
    home: Path, recorded_rest, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open, go into a screen, come back: zero requests, zero keychain reads.

    The snapshot is filled through the recorded transport first. Then the
    patch is undone, so the start screen reads with the client `fs` ships:
    `no_socket` fails this test if that client sends one request.
    """

    def recorded(profile, *, fresh=False, cached_only=False, token_provider=None):
        return FabricClient(
            profile,
            fresh=fresh,
            cached_only=cached_only,
            token_provider=lambda: FIXTURE_TOKEN,
            transport=recorded_rest.transport,
        )

    real = estate_port.open_client
    with monkeypatch.context() as patch:
        patch.setattr(estate_port, "open_client", recorded)
        fill_the_snapshot()
    assert estate_port.open_client is real, "the control: the real client is back"
    filled = len(recorded_rest.requests)
    assert filled > 0, "the control: the snapshot was filled"
    fake_keyring.calls.clear()

    reads: list[start.Numbers] = []
    read = start.read_numbers

    def counted() -> start.Numbers:
        reads.append(read())
        return reads[-1]

    monkeypatch.setattr(start, "read_numbers", counted)
    async with start.StartApp(start.StartScreen(sweep=False)).run_test(
        size=SIZE
    ) as pilot:
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        screen = pilot.app.screen
        assert len(reads) == 1, "read on open"
        assert screen.numbers.healthy.endswith("%") and not screen.numbers.empty
        await tap(pilot, "down", "down", "down", "enter", "down", "enter")
        assert isinstance(pilot.app.screen, connect.ConnectScreen)
        await back_to_the_menu(pilot)
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        assert len(reads) == 2, "read on open, and again on the way back"
        assert reads[1] == reads[0] and not reads[1].empty
    assert len(recorded_rest.requests) == filled
    assert fake_keyring.calls == {}


async def test_a_sweep_outlives_esc_and_logs_opened_again_starts_no_second_one(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`R`, `esc`, Logs again, `R`: one sweep. The first one stops before its
    next tenant, and its result is dropped with no widget write."""
    began, gate = threading.Event(), threading.Event()
    calls: list[list[str]] = []

    def slow(profile, workspace_ids) -> sweep_port.SweepResult:
        calls.append(list(workspace_ids))
        began.set()
        assert gate.wait(10)
        return sweep_port.SweepResult(workspaces=tuple(workspace_ids))

    acme = ProfileStore.load().profiles["acme"]
    two_tenants = [(acme, ["w-one"]), (acme, ["w-two"])]
    monkeypatch.setattr(logs, "sweep", slow)
    monkeypatch.setattr(logs.LogsScreen, "targets", lambda self: two_tenants)
    async with started().run_test(size=SIZE) as pilot:
        try:
            await pick(pilot, "Logs")
            first = pilot.app.screen
            assert isinstance(first, logs.LogsScreen)
            await pilot.press("R")
            for _ in range(200):
                if began.is_set():
                    break
                await pilot.pause(0.01)
            assert began.is_set() and first.busy is True

            await back_to_the_menu(pilot, workers=False)
            assert not first.is_attached
            await tap(pilot, "enter", workers=False)
            second = pilot.app.screen
            assert isinstance(second, logs.LogsScreen) and second is not first
            assert second.busy is True, "the flag is the app's, not the screen's"
            await tap(pilot, "R", workers=False)
            assert "already sweeping" in screen_text(pilot.app)
            assert calls == [["w-one"]], "one sweep, on one tenant"

            written: list[str] = []
            monkeypatch.setattr(first, "say", lambda *a, **k: written.append("say"))
            monkeypatch.setattr(first, "refill", lambda: written.append("refill"))
        finally:
            gate.set()
        for _ in range(300):
            if not second.busy:
                break
            await pilot.pause(0.01)
        assert second.busy is False, "the app is free for the next sweep"
        assert calls == [["w-one"]], "the second tenant was never asked"
        assert written == [], "nothing is drawn on a screen that is gone"

        # And now a sweep starts again, from the screen that is up.
        await tap(pilot, "R")
        for _ in range(300):
            if len(calls) == 3 and not second.busy:
                break
            await pilot.pause(0.01)
        assert calls == [["w-one"], ["w-one"], ["w-two"]]
        assert "swept 2 workspaces" in screen_text(pilot.app)


# -- the pill -----------------------------------------------------------


def test_the_pill_is_rounded_by_default_and_square_on_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert brand.caps() == brand.CAPS
    on = brand.pill("Radar", True, 8)
    assert on.plain.startswith(brand.CAPS[0]) and on.plain.endswith(brand.CAPS[1])
    brand.use_pill(PILL_SQUARE)
    square = brand.pill("Radar", True, 8)
    assert brand.caps() == brand.SQUARE_CAPS == (" ", " ")
    assert not set(brand.CAPS) & set(square.plain), "no Powerline glyph"
    assert square.cell_len == on.cell_len, "nothing moves when the shape changes"
    assert square.plain.strip() == "Radar"
    # `NO_COLOR` forces square over the setting.
    brand.use_pill(PILL_ROUNDED)
    monkeypatch.setenv("NO_COLOR", "")
    assert brand.caps() == brand.SQUARE_CAPS
    assert not set(brand.CAPS) & set(brand.pill("Radar", True).plain)
    assert not set(brand.CAPS) & set(start.pick("Radar", True).plain)
    # One setting moves them all: no screen draws a cap of its own.
    for path in sorted(Path(start.__file__).parent.glob("*.py")):
        if path.name != "brand.py":
            source = path.read_text(encoding="utf-8")
            assert "CAPS" not in source, path.name
            assert not set(brand.CAPS) & set(source), path.name


def test_the_pill_is_a_top_level_key_that_every_save_keeps(home: Path) -> None:
    path = home / "profiles.yml"
    assert ProfileStore.load().pill is None
    assert ProfileStore.load().pill_shape == PILL_ROUNDED
    store = ProfileStore.load()
    store.radar_interval = 20
    store.repo_map = {str(home): "acme"}
    store.save()
    before = yaml.safe_load(path.read_text())
    assert "pill" not in before, "no key until one is set"

    store = ProfileStore.load()
    store.pill = PILL_SQUARE
    store.save()
    after = yaml.safe_load(path.read_text())
    assert after.pop("pill") == "square"
    assert after == before
    store = ProfileStore.load()
    assert store.pill_shape == PILL_SQUARE and not store.pill_unknown

    # A save by any other command keeps the pill, and every command sets it.
    for command in (("version",), ("clients", "use", "beta")):
        brand.use_pill(PILL_ROUNDED)
        assert brand.caps() == brand.CAPS
        assert run(*command).exit_code == 0, command
        assert brand.caps() == brand.SQUARE_CAPS, command
    kept = yaml.safe_load(path.read_text())
    assert kept["pill"] == "square" and kept["active"] == "beta"
    assert kept["radar_interval"] == 20 and kept["profiles"] == before["profiles"]


def test_an_unknown_pill_is_the_default_and_selftest_says_so(home: Path) -> None:
    path = home / "profiles.yml"
    clean = path.read_text()
    for value in ["hexagon", "ROUNDED", "7", "[1, 2]", "{a: b}", "true", "''"]:
        path.write_text(clean + f"pill: {value}\n")
        store = ProfileStore.load()
        assert store.pill_unknown and store.pill_shape == PILL_ROUNDED, value
        check = doctor.check_config()
        assert check.status == doctor.STATUS_WARN, value
        assert "pill" in check.detail and "rounded" in check.detail, value
        assert "hexagon" not in check.detail + check.fix, "the field, never the value"
        # No command stops for it, and a save writes the value back as it was.
        assert run("clients", "use", "beta").exit_code == 0, value
        assert yaml.safe_load(path.read_text())["pill"] == yaml.safe_load(value)
    # The pill is said beside the line about the active profile, not over it.
    path.write_text(clean + "pill: hexagon\n")
    check = doctor.check_config()
    assert check.status == doctor.STATUS_WARN
    assert check.detail.startswith("2 profile(s), active acme · pill is not")
    assert check.fix.startswith("set `pill:`")
    path.write_text(clean.replace("active: acme", "active: null") + "pill: hexagon\n")
    check = doctor.check_config()
    assert check.status == doctor.STATUS_WARN
    assert "2 profile(s), none active" in check.detail
    assert "pill is not one of rounded, square" in check.detail
    assert "fs clients use" in check.fix and "set `pill:`" in check.fix
    assert "hexagon" not in check.detail + check.fix
    # A known pill changes nothing.
    path.write_text(clean + "pill: square\n")
    assert doctor.check_config().detail == "2 profile(s), active acme"
    assert doctor.check_config().status == doctor.STATUS_PASS


# -- the pass colour ----------------------------------------------------


def test_every_state_style_is_an_ansi_name_but_the_two_failed_rows() -> None:
    """ADR 0003 §2: the theme picks the shade of a state. Hex is brand.

    Two styles are the exception, and they are named here so the gap is not
    hidden: a failed row on the Radar screen and on the Logs screen is bold
    `KPI_BAD`, a hex red. That is the locked look of those two screens.
    """
    assert not hasattr(tokens, "FABRIC_GREEN")
    assert tokens.HEALTH_STYLE[tokens.HEALTH_OK] == tokens.OK_GREEN == "green"
    states = {
        **{f"health {k}": v for k, v in tokens.HEALTH_STYLE.items()},
        **{f"selftest {k}": v for k, v in doctor.STATUS_STYLE.items()},
        **{f"blip {k}": v for k, v in blip.STATE.items()},
        **{f"clients {k}": v for k, v in clients.S_STYLE.items()},
        **{f"radar {k}": v for k, v in radar_screen.STATE_STYLE.items()},
        "logs fail": logs.FAIL_STYLE,
    }
    locked = {"radar fail", "logs fail"}
    assert locked <= set(states), "the control: the two exceptions are checked"
    for name, style in states.items():
        if name in locked:
            assert style == f"bold {tokens.KPI_BAD}", name
        else:
            assert "#" not in style, name
    # The pass glyph of Logs is drawn in the same green.
    source = Path(logs.__file__).read_text(encoding="utf-8")
    assert "Text(GLYPH_PASS, style=OK_GREEN)" in source
    # No source file names the retired green.
    retired = "FABRIC_" + "GREEN"
    for path in sorted((ROOT / "src").rglob("*.py")):
        assert retired not in path.read_text(encoding="utf-8"), path.name


def test_a_success_line_is_green_and_read_only_is_quiet(
    home: Path, forced_tty
) -> None:
    result = run(
        "clients", "use", "beta",
        FORCE_COLOR="1", COLORTERM="truecolor", TERM="xterm-256color",
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    line = next(ln for ln in result.stdout.splitlines() if "active profile" in ln)
    assert line.startswith("\x1b[32m✓"), "the ANSI name, so the theme picks it"
    assert "38;2;" not in line
    # Read-only is a mode, not a check that passed: dim, never a hex colour.
    profile = ProfileStore.load().get("acme")
    banner = render.banner_text(profile, "active", "blip")
    at = banner.plain.index("read-only")
    styles = [str(s.style) for s in banner.spans if s.start <= at < s.end]
    assert styles == [tokens.DIM]
    for span in banner.spans:
        if "#" in str(span.style):
            # Brand only: the tag and the client's own accent.
            assert banner.plain[span.start : span.end].strip(" ·") in {
                "fs · blip",
                "acme",
            }


# -- the prototype is gone ----------------------------------------------


def test_no_prototype_name_remains() -> None:
    """The old module name is built from two parts, so this file is no hit."""
    name = "watch_" + "prototype"
    files = [ROOT / "pyproject.toml"]
    for folder in ("src", "tests"):
        files += [
            path
            for path in (ROOT / folder).rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        ]
    assert len(files) > 50, "the control: the walk found the tree"
    hits = [
        str(path.relative_to(ROOT))
        for path in files
        if name in path.name or name.encode() in path.read_bytes()
    ]
    assert hits == []
    # The screens it held are real modules, and the host opens those.
    assert {"logs", "clients", "auth", "connect"} == set(host.SCREENS)
    registered = typer.main.get_command(app).commands  # type: ignore[attr-defined]
    assert "prototype" not in {param.name for param in registered["radar"].params}
