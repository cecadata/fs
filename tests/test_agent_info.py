"""`fs --agent-info`, `schema_version` and the pinned schemas (#104).

- `fs --agent-info` prints `AGENTS.md` byte for byte, from the one copy, and
  reads no config, whatever follows it.
- `fs --json --agent-info` is the command tree, walked: every command, its
  options, its exit codes and its pinned schema.
- Every `--json` object has `schema_version`, the one constant.
- Every `--json` run of the suite is checked against the pin of its command
  (`tests/pins.py`, the `json_pins` fixture of `conftest.py`). This file holds
  the pins themselves: one per command, full, and hashed in `core/contract.py`.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

import pins
from fabricsensei.cli import agent_info, app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import contract

runner = CliRunner()

ROOT = Path(__file__).parent.parent
ROOT_GROUP = typer.main.get_command(app)
AGENTS = pins.AGENTS
COMMANDS = {pins.schema_name(path): cmd for path, cmd, _ in agent_info.walk(ROOT_GROUP)}

#: Commands with no object on exit 0 or 1: a group typed with no subcommand,
#: and `fs radar`, a screen that answers `--json` with the envelope only.
NO_ANSWER = {name for name, cmd in COMMANDS.items() if hasattr(cmd, "commands")} | {
    "radar"
}


def test_the_checker_sees_each_kind_of_change() -> None:
    """The control: the pin check is not blind."""
    pin = pins.derive({"a": 1, "b": [{"c": "x"}], "writes": {"dev": "id"}, "d": None})
    rows = [
        # (the object, the problem it has)
        ({"a": 2, "b": [], "writes": {}, "d": None}, None),
        ({"a": 2, "b": [{"c": "y"}], "writes": {"x": "y"}, "d": None}, None),
        ({"b": [], "writes": {}, "d": None}, ".a: missing"),
        ({"a": 2, "b": [], "writes": {}, "d": None, "e": 1}, ".e: a key the pin"),
        ({"a": "2", "b": [], "writes": {}, "d": None}, ".a: string"),
        ({"a": 2, "b": [{"c": 1}], "writes": {}, "d": None}, ".b[].c: integer"),
        ({"a": 2, "b": [], "writes": {"x": 1}, "d": None}, ".writes.<x>: integer"),
        ({"a": 2, "b": [], "writes": {}, "d": "now"}, ".d: string"),
    ]
    for body, problem in rows:
        found = pins.check(body, pin)
        if problem is None:
            assert found == [], (body, found)
        else:
            assert any(line.startswith(problem) for line in found), (body, found)
    same = pins.merge(pins.derive({"a": 1}), pins.derive({"a": None}))
    assert same["anyOf"][0]["properties"]["a"]["type"] == ["integer", "null"]


def test_an_object_that_loses_a_key_fits_no_variant() -> None:
    """Objects keep each variant they were seen in, at the top, inside and on
    exit 2, so no key can go in silence. A write binds its variant to its
    `status`: a done write that loses `journal_ids` is not a noop."""
    done = {"operation": "x", "status": "done", "journal_ids": [1]}
    noop = {"operation": "x", "status": "noop"}
    blip = {"rows": [], "unreadable": [{"scope": "acme/dev", "detail": "403"}]}
    blip_clean = {"rows": [{"model": "Sales"}], "unreadable": []}
    nobody = {"error": "e", "unanswered": ["profile"], "count": 0, "rows": []}
    usage = {"error": "e", "unanswered": ["usage"]}
    rows = [
        # (the runs that make the pin, the object, whether it fits)
        ([done, noop], done, True),
        ([done, noop], noop, True),
        ([done, noop], {"operation": "x", "status": "done"}, False),
        ([done, noop], {**noop, "journal_ids": [1]}, False),
        ([blip, blip_clean], blip, True),
        ([blip, blip_clean], {**blip, "unreadable": [{"detail": "403"}]}, False),
        ([nobody, usage], nobody, True),
        ([nobody, usage], usage, True),
        ([nobody, usage], {**usage, "unanswered": ["profile"]}, False),
        ([nobody, usage], {k: v for k, v in nobody.items() if k != "rows"}, False),
    ]
    for runs, body, fits in rows:
        pin = pins.merge_all(pins.derive(run) for run in runs)
        assert (pins.check(body, pin) == []) is fits, body
    # Two variants of one discriminator where one is a part of the other: the
    # pin is refused, since the smaller one would take an object that lost keys.
    loose = pins.merge_all(pins.derive(run) for run in ({"a": 1}, {"a": 1, "b": 2}))
    assert pins.subsets(loose) == ["top: ['b'] can go"]
    assert pins.subsets(pins.merge_all(pins.derive(r) for r in (done, noop))) == []
    # On the real pins: a done write requires `journal_ids`, a planned one
    # `plan_hash`, so neither can lose it and pass as the other.
    bound = {"done": "journal_ids", "planned": "plan_hash"}
    seen = set()
    for path in pins.PINS.glob("*.json"):
        pin = pins.load(path.stem) or {}
        for side in ("answer", "error"):
            for variant in (pin.get(side) or {}).get("anyOf", []):
                status = variant["properties"].get("status", {}).get("enum", [None])
                if status[0] in bound:
                    assert bound[status[0]] in variant["required"], (path.stem, side)
                    seen.add(path.stem)
    assert {"git_commit", "run", "takeover", "schedule_set", "access"} <= seen


def test_every_json_run_of_the_suite_is_held_to_its_pin(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook is on: a run whose object the pin does not take fails the test
    that ran it, a key gone or a key new alike."""
    real = pins.load("version")
    (variant,) = real["answer"]["anyOf"]
    rows = [
        # (the pin of `fs version`, what the failure names)
        ({**variant, "properties": {}}, "version"),
        ({**variant, "required": [*variant["required"], "gone"]}, "gone"),
    ]
    rows = [
        ({**real, "answer": {**real["answer"], "anyOf": [changed]}}, word)
        for changed, word in rows
    ]
    for pin, word in rows:
        with monkeypatch.context() as patch:
            patch.setattr(pins, "load", lambda name, pin=pin: pin)
            with pytest.raises(AssertionError) as failed:
                runner.invoke(app, ["--json", "version"])
        assert "version.json" in str(failed.value), word
    assert runner.invoke(app, ["--json", "version"]).exit_code == 0


# -- the pins -------------------------------------------------------------


def walk_schema(node: dict[str, Any] | None, where: str = ""):
    """Every schema node of a pin, with its place."""
    if not node:
        return
    if "type" in node:
        yield where, node
    for variant in node.get("anyOf", []):
        yield from walk_schema(variant, where)
    for name, child in (node.get("properties") or {}).items():
        yield from walk_schema(child, f"{where}.{name}")
    if isinstance(node.get("additionalProperties"), dict):
        yield from walk_schema(node["additionalProperties"], f"{where}.<key>")
    yield from walk_schema(node.get("items"), f"{where}[]")


def test_every_command_has_a_full_pin() -> None:
    """One pin per command and no other. Each names its command, holds every
    exit code its `AGENTS.md` rows state, has an answer unless it has none,
    gives each list the shape of its rows and each map the type of its
    values, and has a variant that requires each answer line of the doc."""
    pinned = {path.stem for path in pins.PINS.glob("*.json")}
    assert set(COMMANDS) - pinned == set(), "a command with no pin"
    assert pinned - set(COMMANDS) == {pins.LIST, pins.AGENT_INFO, pins.ENVELOPE}
    untyped: list[str] = []
    loose: list[str] = []
    for name in sorted(pinned):
        pin = pins.load(name)
        assert pin, f"{name}: no pin, an empty one, or an old format"
        if name in COMMANDS:
            assert pin["command"] == "fs " + name.replace("_", " "), name
            assert pins.doc_codes(name) <= set(pin["exit_codes"]), name
        assert (pin["answer"] is None) == (name in NO_ANSWER | {pins.ENVELOPE}), name
        for side in ("answer", "error"):
            for where, node in walk_schema(pin[side]):
                if "array" in node["type"] and not node.get("items"):
                    untyped.append(f"{name} {side}{where}[]")
                extra = node.get("additionalProperties")
                if isinstance(extra, dict) and not extra:
                    untyped.append(f"{name} {side}{where}.<key>")
            loose += [f"{name} {side} {place}" for place in pins.subsets(pin[side])]
        answer = pin["answer"] or {}
        shapes = answer.get("anyOf", [answer] if answer else [])
        variants = [set(variant["required"]) for variant in shapes]
        for keys in pins.doc_answers(name):
            required = keys - pins.optional_keys(name, "answer")
            assert required in variants, (name, sorted(keys))
    assert not untyped, "no row shape or no value type: " + " | ".join(untyped)
    assert not loose, "a variant that is a part of another: " + " | ".join(loose)


def pins_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted(pins.PINS.glob("*.json")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def test_a_changed_pin_changes_its_hash_row() -> None:
    """The hash of the pins is recorded with the version. Until v1.0 the
    version stays 1 and its row is edited; a pin that changed with no edit
    of the row fails here, so no shape change ships in silence."""
    hashes = contract.SCHEMA_HASHES
    assert contract.SCHEMA_VERSION == max(hashes) == 1, "1 until v1.0"
    assert hashes[contract.SCHEMA_VERSION] == pins_hash(), (
        f"the pins changed: set row {contract.SCHEMA_VERSION} to {pins_hash()!r}"
    )


def test_the_same_number_is_on_every_kind_of_object(
    config_home: Path, estate_client
) -> None:
    """An answer, a refusal, a usage error, a bare group, the list and
    `--agent-info`: one key, one value. The older constants (`fs show`,
    `fs deploy`, the `schema` of `fs blip`) are that one."""
    from fabricsensei.cli import status
    from fabricsensei.core import show
    from fabricsensei.core.writes import deploy

    rows = [
        (["--json", "version"], 0),
        (["--json", "blip", "nobody"], 2),
        (["--json", "version", "--nope"], 2),
        (["--json", "clients"], 2),
        (["--json"], 0),
        (["--json", "--agent-info"], 0),
    ]
    for args, code in rows:
        result = runner.invoke(app, args)
        assert result.exit_code == code, args
        assert json.loads(result.stdout)["schema_version"] == contract.SCHEMA_VERSION
    for value in (show.SCHEMA_VERSION, deploy.SCHEMA_VERSION, status.JSON_SCHEMA):
        assert value is contract.SCHEMA_VERSION


# -- fs --agent-info -------------------------------------------------------


def test_agent_info_prints_agents_md_from_its_one_copy(config_home: Path) -> None:
    """The text is the file, byte for byte. No config is read for it: a
    config that will not load, a word after it, a command after it. A
    checkout reads the file at the root, and the wheel takes that file and
    the pins in: no copy lives in `src`."""
    want = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    config_home.mkdir(parents=True, exist_ok=True)
    broken = "profiles: [not, a, mapping]\n"
    rows = [
        # (the config, what goes before the flag, what follows it)
        ("", [], []),
        (broken, [], []),
        (broken, [], ["acme"]),
        (broken, [], ["blip", "acme"]),
        # A client that does not exist is not read for it either.
        ("", ["--profile", "nobody"], []),
        ("", ["-p", "nobody"], ["blip"]),
    ]
    for config, before, after in rows:
        (config_home / "profiles.yml").write_text(config, encoding="utf-8")
        line = [*before, "--agent-info", *after]
        result = runner.invoke(app, line)
        assert (result.exit_code, result.stdout) == (0, want), (config, line)
        tree = runner.invoke(app, ["--json", *line])
        assert tree.exit_code == 0 and json.loads(tree.stdout)["doc"], line
    assert agent_info.packaged("AGENTS.md") == ROOT / "AGENTS.md"
    assert agent_info.packaged("schemas") == pins.PINS
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    shipped = project["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert shipped == {
        "AGENTS.md": "fabricsensei/AGENTS.md",
        "tests/fixtures/schemas": "fabricsensei/schemas",
    }
    package = ROOT / "src" / "fabricsensei"
    assert not list(package.rglob("AGENTS.md")), "a second copy can drift"
    assert not (package / "schemas").exists(), "a second copy can drift"


def test_agent_info_is_utf8_bytes_on_a_cp1252_stdout(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redirected stdout on Windows encodes cp1252 and ends lines with CR
    LF. The print goes to its bytes: the file, byte for byte, with no
    UnicodeEncodeError on a glyph cp1252 has not got."""
    want = (ROOT / "AGENTS.md").read_bytes()
    with pytest.raises(UnicodeEncodeError):
        want.decode("utf-8").encode("cp1252")
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="\r\n")
    monkeypatch.setattr(sys, "stdout", out)
    code = ROOT_GROUP.main(["--agent-info"], "fs", standalone_mode=False)
    out.flush()
    assert (code, out.buffer.getvalue()) == (0, want)


class _ByteOnlyStdout:
    """A stdout whose text side refuses a write: only `.buffer` takes one."""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.buffer = io.BytesIO()
        self.text: list[str] = []

    def write(self, text: str) -> int:
        self.text.append(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def test_agent_info_writes_its_bytes_to_the_stdout_buffer(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The print goes to `sys.stdout.buffer` itself, never to a stream put in
    front of it: the buffer holds the file, byte for byte, and the text side
    gets nothing."""
    out = _ByteOnlyStdout()
    monkeypatch.setattr(sys, "stdout", out)
    code = ROOT_GROUP.main(["--agent-info"], "fs", standalone_mode=False)
    assert (code, out.buffer.getvalue()) == (0, (ROOT / "AGENTS.md").read_bytes())
    assert out.text == []


def test_agent_info_json_is_the_walked_command_tree() -> None:
    """Every visible command and option of the parser, none typed by hand,
    in a stable order, each with the exit codes and the schema of its pin."""
    first = runner.invoke(app, ["--json", "--agent-info"])
    assert first.exit_code == 0, first.output
    assert runner.invoke(app, ["--agent-info", "--json"]).stdout == first.stdout
    doc = json.loads(first.stdout)
    assert doc["doc"] == "AGENTS.md" and doc["exit_codes"].keys() == {"0", "1", "2"}
    assert doc["envelope"] == pins.load(pins.ENVELOPE)["error"]

    def visible(command: Any) -> list[str]:
        return [p.name for p in command.params if not getattr(p, "hidden", False)]

    registry: dict[tuple[str, ...], Any] = {}

    def walk(group: Any, prefix: tuple[str, ...] = ()) -> None:
        for name, command in group.commands.items():
            registry[(*prefix, name)] = command
            if hasattr(command, "commands"):
                walk(command, (*prefix, name))

    walk(ROOT_GROUP)
    rows = {tuple(row["path"]): row for row in doc["commands"]}
    assert list(rows) == sorted(rows), "a stable order"
    assert set(rows) == set(registry)
    assert [option["name"] for option in doc["options"]] == visible(ROOT_GROUP)
    for path, row in rows.items():
        assert [p["name"] for p in row["params"]] == visible(registry[path]), path
        pin = pins.load(pins.schema_name(path))
        assert row["exit_codes"] == pin["exit_codes"], path
        assert row["output"] == {"answer": pin["answer"], "error": pin["error"]}
        assert row["section"] in ("Setup", "Estate", "Writes"), path
    facts = [
        # (command, option, kind, type, default, required, repeatable)
        (("logs",), "--limit", "option", "integer", 50, False, False),
        (("logs",), "--sweep", "option", "flag", False, False, False),
        (("rebind",), "scope", "argument", "string", None, True, False),
        (("refresh", "run"), "--wait", "option", "flag", False, False, False),
        (("pipeline",), "--item", "option", "string", None, False, True),
    ]
    for path, flag, kinds, type_, default, required, repeatable in facts:
        (param,) = [
            p for p in rows[path]["params"] if flag in (p["name"], *p["flags"])
        ]
        got = (
            param["kind"], param["type"], param["default"],
            param["required"], param["repeatable"],
        )  # fmt: skip
        assert got == (kinds, type_, default, required, repeatable), (path, flag)
    # `--writable` is listed where it is visible (`fs clients edit`, #235) and
    # nowhere it is hidden (`fs clients add`, `test_docs.py`).
    flags = {
        path: {flag for p in row["params"] for flag in p["flags"]}
        for path, row in rows.items()
    }
    assert "--writable" in flags[("clients", "edit")]
    assert "--writable" not in flags[("clients", "add")]
    hidden = [p.name for p in registry[("clients", "add")].params if p.hidden]
    assert "writable" in hidden


# -- AGENTS.md: a section for every command and every write ----------------


def section_of(name: str) -> str:
    """The text under `### \\`fs <name>\\``, up to the next command heading."""
    heading = re.search(rf"^### `fs {re.escape(name)}`[ \t]*$", AGENTS, re.MULTILINE)
    assert heading, name
    rest = AGENTS[heading.end() :]
    end = re.search(r"^#{2,3} ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def gates(module: Any) -> bool:
    """The module holds the write gate. A package holds every submodule it
    loaded, so the package itself (`fs version`, `fs reset`) is not one."""
    held = vars(module).values()
    return not hasattr(module, "__path__") and any(v is cli_gate for v in held)


def test_agents_md_has_a_section_for_every_command_and_every_write() -> None:
    """Each subcommand is named in the section of its group, and each command
    that goes through the write gate is named in "Writes". Both lists are
    walked from the code, so a new command fails here until it has its text."""
    for path, _, _ in agent_info.walk(ROOT_GROUP):
        assert re.search(rf"\bfs (--json )?{re.escape(' '.join(path))}\b",
                         section_of(path[0])), path  # fmt: skip
    writes = AGENTS.split("\n## Writes\n", 1)[1].split("\n## ", 1)[0]
    gated = {
        path[0]
        for path, command, _ in agent_info.walk(ROOT_GROUP)
        if command.callback and gates(sys.modules[command.callback.__module__])
    }
    assert {"sql-sync", "refresh", "access", "deploy"} <= gated
    for name in sorted(gated):
        assert f"`fs {name}" in writes, name
