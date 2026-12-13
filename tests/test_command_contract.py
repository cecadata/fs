"""The `--json` contract, held for every registered command.

Under `--json` stdout is one JSON object and nothing else, on every exit code.
A caller that parses stdout must never be handed an empty stream and a bare
number.

- Exit `0` or `1`: the command's own payload.
- Exit `2`: an error envelope. `error` says what went wrong and `unanswered`
  names what could not be determined. The object can hold the command's other
  keys too.

Where this comes from. ADR 0001 §6 says that on exit `2` "stdout keeps its
normal (or `--json`) shape". `error` plus `unanswered` is the envelope the
commands wrote first (the `_unanswered` helpers in `cli/ws.py`,
`cli/status.py` and `cli/activity.py`, and the refusal in `cli/radar.py`).
Since #183 the root group holds every exit `2` to it (`ScopeGroup.main`,
`render.end_run`): a usage error of the parser, a group with no subcommand, a
config that will not load and a command's own refusal included. This file has
no known gap and no `xfail`.

Nothing here is listed by hand except the arguments a command needs before it
can succeed. The cases come from the command registry, so a new command joins
this file on the day it is registered. A command that needs arguments fails
`test_success_is_one_json_object` until it has a row in `SUCCESS_ARGS`.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import typer
from rich.text import Text
from typer.testing import CliRunner

from conftest import (
    PBIP_SAMPLE,
    RecordedRest,
    Row,
    every_row,
    fresh_row,
    install_auth_provider,
    install_estate_client,
    install_sweeper,
    materialize_pbip,
)
from fabricsensei.cli import app, render
from fabricsensei.core.contract import SCHEMA_VERSION

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

TENANT = "11111111-2222-3333-4444-555555555555"

#: The key every object has (#104).
VERSION = {"schema_version": SCHEMA_VERSION}

#: Stands for the materialized PBIP fixture in an argument list.
REPO = "{repo}"


def walk(group: Any, prefix: tuple[str, ...] = ()):
    """Every registered command under `group`, groups included."""
    for name, command in sorted(group.commands.items()):
        path = (*prefix, name)
        yield path, command
        if hasattr(command, "commands"):
            yield from walk(command, path)


REGISTRY: dict[tuple[str, ...], Any] = dict(walk(typer.main.get_command(app)))
GROUPS = [path for path, command in REGISTRY.items() if hasattr(command, "commands")]
LEAVES = [path for path in REGISTRY if path not in GROUPS]


def handler(path: tuple[str, ...]) -> str:
    """The function behind a command, as `module:name`."""
    callback = REGISTRY[path].callback
    return f"{callback.__module__.rpartition('.')[2]}:{callback.__name__}"


def label(path: tuple[str, ...]) -> str:
    return " ".join(path)


#: What a command needs, after its name, before it can succeed. Keyed by
#: handler. A command with no row is run bare.
SUCCESS_ARGS: dict[str, tuple[str, ...]] = {
    "profile:add": (
        "gamma", "--tenant-id", TENANT, "--account", "operator@example.invalid",
    ),  # fmt: skip
    "profile:edit": ("acme", "--watch-all"),
    "profile:link": ("Sales",),
    "profile:use": ("beta",),
    "init:init": ("--name", "gamma", "--tenant-id", TENANT, "--no-repo"),
    "cli:reset": ("--state", "--confirm", "reset"),
    "ws:list_items": ("prod",),
    "ws:audit": ("prod", "--repo", REPO),
    "sql_sync:sql_sync_command": ("acme/Sales_LH",),
    "writes:refresh_history": ("acme/Sales", "--workspace", "prod"),
    "writes:refresh_run": ("acme/Sales", "--workspace", "prod"),
    "writes:run_now": ("acme/Sales", "--workspace", "prod"),
    "writes:cancel": ("acme/Sales", "--workspace", "prod"),
    "why:why_command": ("acme/Sales", "--workspace", "prod"),
    "rebind:rebind": ("acme/Sales", "--to", "acme/Sales", "--workspace", "prod"),
    # `fs git` (#152).
    "git:status": ("acme/dev",),
    "git:commit": ("acme/dev",),
    "git:update": ("acme/dev",),
    # `fs pipeline` (#153): the list is a read. The deploy is held in
    # `tests/test_pipeline.py` and the `WRITES`-style row of the gate there.
    "pipeline:pipeline": ("acme",),
    # `fs params` (#150) reads with no `--set`: its success is a read.
    "params:params_command": ("acme/Sales", "--workspace", "prod"),
    "deploy:deploy": ("acme/dev", "--plan"),
    # `fs show` (#103): a read of one item.
    "show:show_command": ("acme/prod/Sales",),
    # `fs takeover` (#155).
    "takeover:takeover": ("acme/Sales", "--workspace", "prod"),
    # `fs access` (#156): the list is a read. The changes are held in
    # `tests/test_access.py`, and in `WRITES` by the handler of the write.
    "access:access": ("acme/prod",),
    # `fs schedule` (#78): the show is a read, the set a write.
    "schedule:show": ("acme/Sales", "--workspace", "prod"),
    "schedule:list_schedules": ("acme",),
    "schedule:set_schedule": ("acme/Sales", "--workspace", "prod", "--times", "06:00"),
}

#: The writes (#145). The fixture's clients have no write opt-in, so on
#: these profiles a write is an envelope that names `tenant`. The object of a
#: write that ran is held in `tests/test_docs.py` and the write's own tests.
WRITES = {
    "sql_sync:sql_sync_command", "writes:refresh_run", "writes:run_now",
    "writes:cancel",
    "rebind:rebind",
    "git:commit", "git:update",  # #152
    "deploy:deploy",
    "takeover:takeover",  # #155
    "schedule:set_schedule",  # #78
}  # fmt: skip

#: Commands that refuse `--json` by design. The refusal is still an envelope.
#: `fs radar` is a live screen, and `--json` is one contract, not a stream
#: (ADR 0002 §3).
REFUSES_JSON = {"radar:radar"}

#: The handlers that answer even when the config will not load. `fs selftest`
#: exists to describe exactly that machine.
ANSWERS_WITHOUT_CONFIG = {"doctor:doctor"}


def needs_an_argument(path: tuple[str, ...]) -> bool:
    return any(param.required for param in REGISTRY[path].params)


def success_args(path: tuple[str, ...], repo: Path) -> list[str]:
    row = SUCCESS_ARGS.get(handler(path), ())
    return [str(repo) if arg == REPO else arg for arg in row]


def invoke(*args: str):
    return runner.invoke(app, ["--json", *args], env={"COLUMNS": "200"})


def envelope(result: Any) -> dict[str, Any]:
    """Stdout as the one JSON object it must be, on any exit code."""
    crash = result.exception
    assert crash is None or isinstance(crash, SystemExit), repr(crash)
    assert result.exit_code in (0, 1, 2), result.output
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError:
        body = None
    assert isinstance(body, dict), f"stdout is not JSON: {result.stdout[:200]!r}"
    if result.exit_code == 2:
        assert isinstance(body.get("error"), str) and body["error"], body
        assert "\n" not in body["error"], "one sentence, not a usage dump"
        assert isinstance(body.get("unanswered"), list) and body["unanswered"], body
        assert all(isinstance(name, str) and name for name in body["unanswered"])
    else:
        assert "error" not in body, "an envelope key on an answer"
    return body


@pytest.fixture
def home(
    config_home: Path,
    estate_client,
    auth_provider,
    sweeper,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """The fixture profiles, with every tenant read on a recorded backend."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return config_home


def row_home(row: Row) -> tuple[Path, Path]:
    """What `home` and `pbip_sample` give a test, new for one row."""
    row.home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, row.home / "profiles.yml")
    row.patch.chdir(row.home)
    install_estate_client(row.patch, RecordedRest())
    install_auth_provider(row.patch)
    install_sweeper(row.patch)
    return row.home, materialize_pbip(PBIP_SAMPLE, row.root / "repo")


def each_command(
    tmp_path: Path, paths: list, check: Callable[[tuple[str, ...], Path, Path], None]
) -> None:
    """Run `check(path, home, repo)` for every command path, each on a home of
    its own, and every path is run."""
    number = iter(range(len(paths)))

    def one(path: tuple[str, ...]) -> None:
        with fresh_row(tmp_path / f"row-{next(number)}") as fresh:
            check(path, *row_home(fresh))

    assert every_row(paths, one, label) == len(paths)


# -- the registry is walked, not listed ----------------------------------


def test_the_registry_is_not_empty() -> None:
    """A walker that finds nothing passes every case below for free."""
    assert len(LEAVES) >= 10
    assert ("version",) in LEAVES
    assert GROUPS


def test_every_argument_row_names_a_registered_handler() -> None:
    """A row for a command that was renamed or removed tests nothing."""
    registered = {handler(path) for path in LEAVES}
    assert set(SUCCESS_ARGS) | REFUSES_JSON <= registered


# -- success -------------------------------------------------------------


def test_success_is_one_json_object(tmp_path: Path) -> None:
    def check(path: tuple[str, ...], home: Path, repo: Path) -> None:
        result = invoke(*path, *success_args(path, repo))
        body = envelope(result)
        if handler(path) in REFUSES_JSON:
            assert result.exit_code == 2, result.output
        elif handler(path) in WRITES:
            assert (result.exit_code, body["unanswered"]) == (2, ["tenant"])
        else:
            assert result.exit_code in (0, 1), result.output

    each_command(tmp_path, LEAVES, check)


# -- error ---------------------------------------------------------------


def test_a_bare_command_is_one_json_object(tmp_path: Path) -> None:
    """No arguments at all: a payload, or an envelope that says what is missing."""

    def check(path: tuple[str, ...], home: Path, repo: Path) -> None:
        result = invoke(*path)
        body = envelope(result)
        if path in GROUPS:
            # A group with no subcommand: the envelope, never the help text.
            assert result.exit_code == 2, result.output
            assert body["unanswered"] == ["usage"]
            assert [row["name"] for row in body["commands"]] == sorted(
                REGISTRY[path].commands
            )
        elif needs_an_argument(path):
            # The parser stopped the line before any command code ran.
            assert result.exit_code == 2, result.output
            assert body == {"error": body["error"], "unanswered": ["usage"], **VERSION}

    each_command(tmp_path, [*GROUPS, *LEAVES], check)


def test_a_config_that_will_not_load_is_one_json_object(tmp_path: Path) -> None:
    def check(path: tuple[str, ...], home: Path, repo: Path) -> None:
        (home / "profiles.yml").write_text("profiles: [not, a, mapping]\n")
        result = invoke(*path, *success_args(path, repo))
        body = envelope(result)
        if handler(path) not in ANSWERS_WITHOUT_CONFIG:
            assert result.exit_code == 2, result.output
            assert body["unanswered"] == ["config"]
            assert "a, mapping" not in result.stdout, "the config is never quoted"

    each_command(tmp_path, LEAVES, check)


def test_an_unknown_option_is_an_error_envelope(tmp_path: Path) -> None:
    def check(path: tuple[str, ...], home: Path, repo: Path) -> None:
        result = invoke(*path, "--no-such-option")
        assert result.exit_code == 2, result.output
        body = envelope(result)
        assert body == {"error": body["error"], "unanswered": ["usage"], **VERSION}
        assert "--no-such-option" in body["error"]
        # The usage text stays where a person reads it.
        assert "Usage: fs" in result.stderr

    each_command(tmp_path, [*GROUPS, *LEAVES], check)


def test_a_run_holds_one_object_and_a_clean_error_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The rules of `render.end_run`, without a command in the way."""
    # A second object, or a value that is no object, is a bug: it raises.
    for second, error in [({"b": 2}, RuntimeError), ([1], TypeError)]:
        render.begin_run(json_mode=True)
        if isinstance(second, dict):
            render.emit_json({"a": 1})
        with pytest.raises(error):
            render.emit_json(second)
        render.end_run(None)
    capsys.readouterr()

    # The `✗` line that becomes `error` loses its control bytes.
    render.begin_run(json_mode=True)
    render.console(stderr=True).print(Text("✗ no model \x1b[31mSales\x07‮ here"))
    render.end_run(2)
    assert json.loads(capsys.readouterr().out) == {
        "error": "no model [31mSales here",
        "unanswered": ["command"],
        **VERSION,
    }


def test_a_reader_that_left_ends_the_run_with_no_traceback(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fs --json blip | head`: the pipe closes under the write. Exit 1, as
    click does for a closed pipe, and no traceback."""

    def closed(payload: Any) -> None:
        raise BrokenPipeError

    monkeypatch.setattr(render, "_write_json", closed)
    for line in (["--json", "version"], ["--json", "logs", "nobody"]):
        result = runner.invoke(app, line)
        assert isinstance(result.exception, SystemExit), repr(result.exception)
        assert result.exit_code == 1, line
        assert "Traceback" not in result.output + result.stderr, line


def test_the_envelope_follows_json_wherever_it_is_typed(home: Path) -> None:
    """`--json` is read before the parser runs, so a usage error after it, or
    before it, still gets the envelope. Without `--json` stdout stays empty."""
    rows = [
        # (the line, stdout is an envelope)
        (["--json", "version", "--nope"], True),
        (["version", "--nope", "--json"], True),
        (["--json", "--nope"], True),
        (["--profile", "acme", "--json", "version", "--nope"], True),
        (["version", "--nope"], False),
        (["version", "--nope", "--", "--json"], False),
    ]
    for line, wants in rows:
        result = runner.invoke(app, line, env={"COLUMNS": "200"})
        assert result.exit_code == 2, line
        if not wants:
            assert result.stdout == "", line
            continue
        assert json.loads(result.stdout)["unanswered"] == ["usage"], line
