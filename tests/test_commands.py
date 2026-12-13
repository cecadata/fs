"""Command names (#133): the menu names the commands (ADR 0003 §8, ADR 0004 §7).

- The new names exist. An old name prints `renamed: fs <new>` and exits 2 (#144).
- `fs logs` keeps every option of the sweep.
- `fs <client>` is Blip for that client; any other word exits 2 with a hint.
- A profile cannot take a command's name, an old name included.
- A bare command on a terminal opens its screen; anything else prints.
"""

from __future__ import annotations

import builtins
import contextlib
import json
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import typer
from textual.binding import Binding
from textual.screen import Screen
from typer.testing import CliRunner

import fabricsensei.cli as cli
from fabricsensei.cli import EPILOG, agent_info, app
from fabricsensei.cli import activity as activity_cmd
from fabricsensei.cli.screens import host
from fabricsensei.cli.screens import radar as radar_screen
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import (
    COMMAND_NAMES,
    RENAMED,
    ProfileError,
    ProfileStore,
)

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

TENANT = "11111111-2222-3333-4444-555555555555"

MENU = ("radar", "blip", "logs", "clients", "connect", "auth", "selftest")


def run(*args: str, **kwargs: Any):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"}, **kwargs)


def shape(value: Any) -> Any:
    """The keys and types of a payload, without its values."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


@pytest.fixture
def home(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fixture profiles, every tenant read on the recorded transport."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return config_home


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The screens a command would open, recorded. `host.terminal` is set by
    the test."""
    seen: list[str] = []
    monkeypatch.setattr(cli, "open_screen", seen.append)
    return seen


# -- names ----------------------------------------------------------------


def test_the_menu_names_are_visible_and_every_name_is_reserved() -> None:
    registered = typer.main.get_command(app).commands  # type: ignore[attr-defined]
    for name in MENU:
        assert not registered[name].hidden, name
    # Settings is a menu entry only (ADR 0004 §7).
    assert "settings" not in registered
    # An old name is not a command, and it stays reserved.
    assert not set(RENAMED) & set(registered)
    assert set(RENAMED) <= COMMAND_NAMES
    assert set(RENAMED.values()) <= set(MENU)

    # Or a client can shadow a command nobody remembered to reserve. A command
    # of a later version is reserved too: a client named `deploy` today would
    # lose `fs deploy` on the day the command ships. The help announces none of
    # them (#183): it names the commands that exist, and only those.
    assert set(registered) <= COMMAND_NAMES
    announced = {
        name.strip()
        for group in re.findall(r"\(([^)]*)\)", EPILOG.partition(". ")[0])
        for name in group.split(",")
    }
    assert announced == set(registered)
    assert {"deploy", "serve", "show", "run", "cancel"} <= COMMAND_NAMES
    # `host.py` reads the parameter source by name, so it works with click or
    # with typer's own copy of it (`typer>=0.12` allows both).
    assert "_click" not in Path(host.__file__).read_text()


# -- the old names --------------------------------------------------------


def test_an_old_name_prints_the_new_name_and_exits_2(
    home: Path, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One line, whatever follows the old name. No usage, no help, no screen."""
    # On a terminal, where a bare new name would open its screen.
    monkeypatch.setattr(host, "terminal", lambda: True)
    seen: dict[str, str] = {}
    #: What a person types → the new name.
    for typed, new in [
        (("watch",), "radar"),
        (("status",), "blip"),
        (("activity",), "logs"),
        (("profile",), "clients"),
        (("init",), "connect"),
        (("doctor",), "selftest"),
        # A scope, a flag, a subcommand with its arguments, `--help`.
        (("status", "acme/prod", "--failed"), "blip"),
        (("activity", "--sweep", "--no-such-option"), "logs"),
        (("profile", "add", "gamma", "--tenant-id", TENANT), "clients"),
        (("init", "--name", "gamma"), "connect"),
        (("doctor", "--help"), "selftest"),
        # The slash form of a scope: the first segment is the old name.
        (("status/prod",), "blip"),
        (("watch/prod/Sales",), "radar"),
        # A root option, or `--`, before the old name.
        (("--profile", "acme", "status"), "blip"),
        (("-p", "acme", "watch"), "radar"),
        (("--fresh", "activity"), "logs"),
        (("--", "doctor"), "selftest"),
    ]:
        result = run(*typed)
        assert result.exit_code == 2, typed
        assert result.stdout == "", typed
        assert result.stderr == f"renamed: fs {new}\n", typed
        assert "gamma" not in ProfileStore.load().profiles, typed

        # Under `--json` the same line is the exit-2 envelope, alone on stdout.
        # `--json` is typed in front, and at the end too: past `--` a token is
        # data, so that row has the front form only.
        forms = [("--json", *typed)] + ([] if "--" in typed else [(*typed, "--json")])
        for argv in forms:
            result = run(*argv)
            assert result.exit_code == 2, argv
            assert result.stderr == "", argv
            assert json.loads(result.stdout) == {
                "error": f"renamed: fs {new}",
                "unanswered": ["command"],
                "schema_version": SCHEMA_VERSION,
            }, argv
        old = next(w for t in typed if (w := t.partition("/")[0]) in RENAMED)
        seen[old] = new
    assert opened == []
    # Every old name has a row above, and the table in the code agrees.
    assert seen == RENAMED

    # The answer does not need the config: it is the same on any machine.
    (home / "profiles.yml").write_text("profiles: [not, a, mapping]\n")
    result = run("--profile", "acme", "status")
    assert (result.exit_code, result.stderr) == (2, "renamed: fs blip\n")


def test_logs_keeps_every_option_of_the_sweep() -> None:
    """`fs logs` is the function `fs activity` was, behind the screen door.

    The door wraps the function, so the option list is compared with the list
    the function gives when it is registered alone.
    """
    alone = typer.Typer()
    alone.command("probe")(activity_cmd.activity)
    alone.command("other")(lambda: None)
    want = typer.main.get_command(alone).commands["probe"]  # type: ignore[attr-defined]
    logs = typer.main.get_command(app).commands["logs"]  # type: ignore[attr-defined]

    def options(command: Any) -> list[tuple[Any, ...]]:
        return [
            (
                p.name, p.param_type_name, tuple(p.opts), tuple(p.secondary_opts),
                agent_info._type_of(p), p.required, getattr(p, "is_flag", None),
                repr(p.default),
                getattr(p, "help", None),
            )
            for p in command.params
        ]  # fmt: skip

    assert options(logs) == options(want)
    assert logs.help == want.help
    # The list itself, typed here: a flag that is renamed or dropped in the
    # function fails this line, whatever the door does.
    assert [(p.param_type_name, p.name, p.opts) for p in logs.params] == [
        ("argument", "scope", ["scope"]),
        ("option", "action", ["--action"]),
        ("option", "source", ["--source"]),
        ("option", "since", ["--since"]),
        ("option", "failed", ["--failed"]),
        ("option", "limit", ["--limit"]),
        ("option", "sweep", ["--sweep"]),
        ("option", "export", ["--export"]),
        ("option", "all_profiles", ["--all"]),
        ("option", "wide", ["--wide"]),
    ]


def test_a_shape_that_is_not_an_old_command_is_not_renamed(home: Path) -> None:
    """Only the command word is renamed. These shapes are left alone on purpose."""
    #: argv → exit code, the stream, the words on it.
    for argv, code, stream, said in [
        (("--help", "watch"), 0, "stdout", "Usage: "),  # the root help
        (("Watch",), 2, "stderr", "no command or client named 'Watch'"),
        (("stat",), 2, "stderr", "no command or client named 'stat'"),
        (("blip", "status"), 2, "stderr", "status"),  # a scope of Blip
        (("auth", "status"), 1, "stdout", "signed-out"),  # a subcommand of `fs auth`
        (("--json", "acme/Sales"), 0, "stdout", '"rows"'),  # a real client scope
    ]:
        result = run(*argv)
        assert result.exit_code == code, (argv, result.output)
        assert said in getattr(result, stream), (argv, result.output)
        assert "renamed:" not in result.output, argv


def test_fs_client_is_blip_for_that_client(home: Path) -> None:
    after, before = run("--json", "acme"), run("--json", "blip", "acme")
    assert after.exit_code == before.exit_code
    first, second = json.loads(after.stdout), json.loads(before.stdout)
    assert shape(first) == shape(second)
    assert first["count"] == second["count"]


# -- fs <client> ------------------------------------------------------------


def test_an_unknown_name_exits_2_with_a_hint(home: Path) -> None:
    #: word → what the print holds, what it never holds.
    for word, said, never in [
        ("acmee", "did you mean `fs acme`?", ""),
        ("acmee/prod", "did you mean `fs acme/prod`?", ""),
        ("radr", "did you mean `fs radar`?", ""),
        # An old name is not a command, so a near miss is never pointed at one.
        ("statuss", "", "`fs status`"),
        ("zzzzzz", "`fs --help` lists them.", ""),
        ("settings", "", ""),
    ]:
        result = run(word)
        assert result.exit_code == 2, word
        assert said in result.output, word
        assert not never or never not in result.output, word


def test_a_config_that_will_not_load_is_reported_not_called_unknown(
    config_home: Path,
) -> None:
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_text("profiles: [not, a, mapping]\n")
    result = run("acme")
    assert result.exit_code == 2
    assert "no command or client" not in result.output
    assert "profiles" in result.output


# -- a profile cannot take a command's name ------------------------------


def test_a_new_profile_cannot_take_a_command_name(home: Path, auth_provider) -> None:
    # A command of today, and every old name: the old names stay reserved.
    for name in ("logs", *RENAMED):
        result = run(
            "clients", "add", name, "--tenant-id", TENANT,
            "--account", "operator@example.invalid",
        )  # fmt: skip
        assert result.exit_code == 2, name
        assert "fs command" in result.output, name
        assert name not in ProfileStore.load().profiles, name

    # Connect refuses before the sign-in.
    result = run("connect", "--name", "radar", "--tenant-id", TENANT, "--no-repo")
    assert result.exit_code == 2
    assert "fs command" in result.output
    assert auth_provider.calls == []

    # Refused at creation only: an old config must not stop loading.
    store = ProfileStore.load()
    legacy = replace(store.profiles["acme"], name="watch")
    store.profiles["watch"] = legacy
    store.add(legacy, overwrite=True)
    with pytest.raises(ProfileError, match="fs command"):
        store.add(replace(legacy, name="logs"))


# -- bare commands open screens -------------------------------------------


def test_only_a_bare_command_on_a_terminal_opens_its_screen(
    home: Path, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host, "terminal", lambda: True)
    for name in ("logs", "clients", "auth", "connect"):
        result = run(name)
        assert result.exit_code == 0, result.output
        assert opened == [name]
        opened.clear()
    for args in [
        ("logs", "acme"),  # an argument
        ("logs", "--failed"),  # a flag
        ("--json", "logs"),  # --json
        ("logs", "--profile", "acme"),  # a root option, wherever it is typed
        ("clients", "list"),  # a subcommand
        ("auth", "status"),
        ("--fresh", "clients"),
    ]:
        run(*args)
        assert opened == [], args

    # Without a terminal a bare command prints; a bare group prints its help.
    monkeypatch.setattr(host, "terminal", lambda: False)
    for name in ("logs", "clients", "auth", "connect"):
        result = run(name)
        assert opened == [], name
        if name in ("clients", "auth"):
            # Exit 0, as bare `fs` (#87): asking for the help is no error.
            assert result.exit_code == 0, name
            assert "Usage" in result.output, name


def test_connect_with_flags_or_no_screen_runs_in_the_shell(
    home: Path, opened: list[str], auth_provider, openid_lookup, monkeypatch
) -> None:
    monkeypatch.setattr(host, "terminal", lambda: True)
    result = run("connect", "--name", "gamma", "--tenant-id", TENANT, "--no-repo")
    assert result.exit_code == 0, result.output
    assert "gamma" in ProfileStore.load().profiles

    # The hidden flag is how a terminal gets the prompts instead of the
    # Connect screen. It changes nothing else.
    result = run("connect", "--no-screen", input="delta\noperator@home.example\n\n\n")
    assert result.exit_code == 0, result.output
    assert "client name" in result.output
    assert "delta" in ProfileStore.load().profiles
    assert "--no-screen" not in run("connect", "--help").output
    assert opened == []


def test_connect_ends_with_blip(home: Path, auth_provider, openid_lookup) -> None:
    result = run("connect", "--name", "gamma", "--email", "operator@home.example")
    assert result.exit_code == 0, result.output
    assert "B L I P" in result.output


# -- the screen host ------------------------------------------------------


class Probe(Screen[None]):
    BINDINGS = [Binding("escape", "back")]

    def action_back(self) -> None:
        self.app.pop_screen()


async def test_every_screen_opens_and_the_last_esc_goes_back_to_the_shell() -> None:
    for name, screen in {"probe": Probe, **host.SCREENS}.items():
        screen_app = host.ScreenApp(screen)
        async with screen_app.run_test(size=(160, 44)) as pilot:
            assert len(screen_app.screen_stack) == 2, name
            for _ in range(4):
                if screen_app.return_code is not None:
                    break
                await pilot.press("escape")
            assert screen_app.return_code == 0, name


async def test_connect_run_leaves_the_screen_for_the_wizard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0003 §7.3: Run runs the wizard in the shell, through the hidden flag,
    because a bare `fs connect` on a terminal is this screen. Never `init`."""
    ran: list[list[str]] = []

    def record(argv, **_):
        ran.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(radar_screen, "fs_command", lambda: ["fs"])
    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(builtins, "input", lambda *_: "")
    screen_app = host.ScreenApp(host.SCREENS["connect"])
    monkeypatch.setattr(screen_app, "suspend", contextlib.nullcontext)
    async with screen_app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        screen_app.screen.act("run")  # type: ignore[attr-defined]
    assert ran == [["fs", "connect", "--no-screen"]]


GROUPS = ["ws", "clients", "auth", "git", "refresh", "schedule"]


@pytest.mark.parametrize("group", GROUPS)
def test_a_bare_group_prints_its_help_and_exits_0(
    group: str, config_home: Path
) -> None:
    """Dogfood (#87): bare `fs ws` exited 2. A group typed alone with no
    terminal prints its help and exits 0, as bare `fs` does. Under `--json`
    it is still the envelope, exit 2."""
    result = run(group)
    assert result.exit_code == 0, result.output
    assert f"Usage: fs {group}" in result.output
    command = typer.main.get_command(app).commands[group]
    for name in command.commands:  # type: ignore[attr-defined]
        assert name in result.output, (group, name)
    assert run("--json", group).exit_code == 2


def _commands(command: Any, path: tuple[str, ...] = ()):
    yield path, command
    for name, sub in getattr(command, "commands", {}).items():
        yield from _commands(sub, (*path, name))


def test_the_help_formatter_wraps_the_help_text() -> None:
    """Dogfood (#87): a docstring's 88-column breaks were printed as they
    were, so the help wrapped twice. Each paragraph is one line now, and the
    formatter wraps it to the terminal. An item of a list keeps its line."""
    for path, command in _commands(typer.main.get_command(app)):
        for paragraph in (command.help or "").split("\n\n"):
            if paragraph.startswith("\b"):
                continue
            for line in paragraph.splitlines()[1:]:
                assert re.match(r"^(?:[-*]|\d+\.)\s", line), (path, paragraph)
    assert cli.unwrap("a b\n  c d\n\n- one\n  more\n- two") == (
        "a b c d\n\n- one more\n- two"
    )
    # The summary of `fs clients edit` was cut at its source line break.
    wide = run("clients", "--help")
    assert "and which linked workspaces take writes" in wide.output
