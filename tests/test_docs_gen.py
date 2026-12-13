"""The generated docs and the demo (#88, `scripts/docs_gen.py`).

- `docs/commands.md` is what the command tree makes, and names no old command.
- The start screen and Radar render the fictional fleet with zero config: an
  empty config folder, no keychain read, no file written. Their screenshots in
  `docs/screens/` are what the code draws.
- Every `fs` command of the quickstart, in a block or in backticks, is a
  command and flags that exist.

A stale file only fails its test. `scripts/docs_gen.py` writes the files, and
so does this file under `FS_DOCS_UPDATE=1`.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
import typer

from conftest import FakeKeyring, screen_text, settle
from fabricsensei.cli import app
from fabricsensei.cli.agent_info import document
from fabricsensei.cli.screens import start
from fabricsensei.core import demo
from fabricsensei.core.profiles import RENAMED

ROOT = Path(__file__).parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "docs_gen", ROOT / "scripts" / "docs_gen.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


docs_gen = _load()
TREE = document(typer.main.get_command(app))
PATHS = {tuple(command["path"]): command for command in TREE["commands"]}


#: Set to `1` to write the generated files in place of checking them.
UPDATE_ENV = "FS_DOCS_UPDATE"


def renew(made: dict[Path, bytes]) -> None:
    """Fail when a file is not what the code makes. Only `FS_DOCS_UPDATE=1`
    writes it: a plain run never changes the repo."""
    update = os.environ.get(UPDATE_ENV, "").strip() == "1"
    stale = []
    for target, content in made.items():
        if target.is_file() and target.read_bytes() == content:
            continue
        if update:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        else:
            stale.append(str(target.relative_to(ROOT)))
    if stale:
        pytest.fail(
            f"stale: {', '.join(stale)}. Run `uv run python scripts/docs_gen.py`"
            f" or `{UPDATE_ENV}=1 uv run pytest tests/test_docs_gen.py`, then commit."
        )


def test_the_command_reference_is_the_command_tree() -> None:
    renew({docs_gen.COMMANDS_MD: docs_gen.commands_md().encode("utf-8")})


HEADING = re.compile(r"^#{3,} `fs ([a-z -]+)`$", re.MULTILINE)


def test_the_reference_has_one_heading_per_command_and_no_old_name() -> None:
    """ADR 0003 §8 and ADR 0004 §7: every command under the name it has."""
    headings = [tuple(m.split()) for m in HEADING.findall(docs_gen.commands_md())]
    assert headings and sorted(headings) == sorted(PATHS)
    assert not {path[0] for path in headings} & set(RENAMED), "an old name"


@pytest.mark.parametrize("old", sorted(RENAMED))
def test_the_reference_never_names_an_old_command(old: str) -> None:
    assert f"`fs {old}" not in docs_gen.commands_md()


def _seen(name: str, app_: Any, seen: dict[str, str]) -> None:
    seen[name] = screen_text(app_)


@pytest.mark.skipif(sys.platform == "win32", reason="the demo clock needs time.tzset")
async def test_the_demo_renders_on_zero_config(
    config_home: Path, fake_keyring: FakeKeyring, tmp_path: Path
) -> None:
    """`FS_PROTOTYPE_FICTIONAL=1` and nothing else: no config folder, no
    keychain, no tenant (the socket guard holds). Both screens show the fleet
    and say it is fictional, and the screenshots are the committed ones."""
    assert not config_home.exists()
    seen: dict[str, str] = {}
    with docs_gen.demo_world(config_home):
        assert demo.wanted()
        assert isinstance(start._radar(), start.RadarScreen), "Radar of the menu"
        saved = await docs_gen.save_screens(
            tmp_path, settle, lambda name, app_: _seen(name, app_, seen)
        )
    assert "4 clients  │  7 workspaces  │  76% healthy · 7 unknown" in seen["start.svg"]
    assert "› fictional fleet · not your data" in seen["start.svg"]
    assert "every client · fictional" in seen["radar.svg"], "the scope line says so"
    assert "28  items" in seen["radar.svg"]
    for client in demo.FLEET:
        assert client.name in seen["radar.svg"]
    assert not config_home.exists(), "zero config: no file read or written"
    assert fake_keyring.calls == {}, "no keychain call"
    assert sorted(shot.name for shot in saved) == ["radar.svg", "start.svg"]
    renew({docs_gen.SCREENS / shot.name: shot.read_bytes() for shot in saved})


FENCE = re.compile(r"```\n(.*?)```", re.DOTALL)
INLINE = re.compile(r"`([^`\n]+)`")
#: A leading `NAME=value ` of a shell line: `FS_PROTOTYPE_FICTIONAL=1 fs`.
ENV_PREFIX = re.compile(r"^(?:[A-Z_][A-Z0-9_]*=\S*\s+)+")
ROOT_FLAGS = {flag for o in TREE["options"] for flag in o["flags"]}
ROOT_VALUES = {"--profile", "-p"}


def _command(text: str) -> str | None:
    line = ENV_PREFIX.sub("", text.strip())
    return line if line == "fs" or line.startswith("fs ") else None


def fs_lines(name: str) -> list[str]:
    """Every `fs` command of a doc: each line of a code block, and each
    inline command in backticks outside the blocks."""
    text = (ROOT / "docs" / name).read_text(encoding="utf-8")
    found = [line for block in FENCE.findall(text) for line in block.splitlines()]
    found += INLINE.findall(FENCE.sub("", text))
    return list(dict.fromkeys(c for c in map(_command, found) if c))


def unknown(line: str) -> list[str]:
    """The words of an `fs` line the parser lacks: a command or a flag."""
    words = shlex.split(ENV_PREFIX.sub("", line))[1:]
    path: tuple[str, ...] = ()
    rest: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word in ROOT_VALUES:
            skip = True
        elif word in ROOT_FLAGS:
            continue
        elif not rest and not word.startswith("-") and (*path, word) in PATHS:
            path = (*path, word)
        else:
            rest.append(word)
    if not path and rest and not rest[0].startswith("-"):
        # `fs <client>` is `fs blip <client>` (ADR 0004 §7), for a word that
        # is a client's name. An old command name is never a client's.
        if rest[0] in RENAMED:
            return [rest[0]]
        path = ("blip",)
    if not path:
        return [] if not rest or rest[0] in ("--help",) else [rest[0]]
    flags = {f for p in PATHS[path]["params"] for f in p["flags"]} | {"--help"}
    return [w.split("=")[0] for w in rest if w.startswith("-") and w.split("=")[0]
            not in flags]  # fmt: skip


def test_the_line_check_sees_a_word_the_parser_lacks() -> None:
    assert unknown("fs blip acme --nope") == ["--nope"]
    assert unknown("fs --json connect --name acme --email a@acme.example") == []
    assert unknown("fs status acme") == ["status"]
    assert unknown("FS_PROTOTYPE_FICTIONAL=1 fs radar --nope") == ["--nope"]
    assert unknown("fs acme --failed") == []
    assert _command("FS_PROTOTYPE_FICTIONAL=1 fs radar") == "fs radar"
    assert _command("fabric-sensei") is None


@pytest.mark.parametrize("line", fs_lines("quickstart.md"))
def test_every_fs_line_of_the_quickstart_parses(line: str) -> None:
    assert unknown(line) == []


def test_the_quickstart_check_reads_blocks_inline_and_env_prefixed_lines() -> None:
    lines = fs_lines("quickstart.md")
    assert "fs radar" in lines, "FS_PROTOTYPE_FICTIONAL=1 fs radar, in a block"
    assert "fs logs acme --sweep" in lines, "inline, in backticks"
