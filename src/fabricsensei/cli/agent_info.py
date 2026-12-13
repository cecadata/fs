"""`fs --agent-info`: the whole contract for an agent, in one read (#104).

- `fs --agent-info` prints `AGENTS.md`, byte for byte.
- `fs --json --agent-info` prints every command, its arguments and options
  (type, default, required, repeatable), its exit codes and the pinned schema
  of its `--json` object. The command list is **walked from the command tree**,
  never typed here: a command joins the moment it is registered.

**One copy of each file.** `AGENTS.md` sits at the repo root and the pinned
schemas under `tests/fixtures/schemas/`. The wheel takes both in as package
data (`pyproject.toml`, `force-include`): `fabricsensei/AGENTS.md` and
`fabricsensei/schemas/`. An installed `fs` reads them there. A checkout,
editable installs included, has no copy in the package, so `fs` reads the two
in place. No file is copied into `src`, so no copy can drift.
"""

from __future__ import annotations

import json
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, get_args

from fabricsensei import __version__
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, EXIT_FINDINGS

#: The agent doc, as the wheel names it and as the checkout names it.
AGENTS_FILE = "AGENTS.md"
#: The pinned schemas, as the wheel names them.
SCHEMA_DIR = "schemas"

#: The repo root of a checkout: `src/fabricsensei/cli/agent_info.py`.
CHECKOUT = Path(__file__).resolve().parents[3]

#: Where a checkout holds each file the wheel takes in.
IN_CHECKOUT = {
    AGENTS_FILE: CHECKOUT / AGENTS_FILE,
    SCHEMA_DIR: CHECKOUT / "tests" / "fixtures" / "schemas",
}

#: The schema of a line that names no command: the exit-2 envelope.
ENVELOPE = "_envelope"

EXIT_CODES = {
    str(EXIT_CLEAN): "clean: the command answered and found nothing to report",
    str(EXIT_FINDINGS): "findings: the command answered, and the answer holds "
    "something to look at",
    str(EXIT_ERROR): "no answer: stdout is the error envelope under --json",
}


def packaged(name: str) -> Traversable | Path:
    """A file the wheel ships, read from the package or from the checkout."""
    shipped = resources.files("fabricsensei").joinpath(name)
    if shipped.is_file() or shipped.is_dir():
        return shipped
    return IN_CHECKOUT[name]


def agents_md() -> str:
    """`AGENTS.md`, as it is."""
    return packaged(AGENTS_FILE).read_text(encoding="utf-8")


def schema_name(path: tuple[str, ...]) -> str:
    """The file name of a command's pin: `refresh run` is `refresh_run`."""
    return "_".join(path)


def schema(name: str) -> dict[str, Any] | None:
    """One pinned schema, or `None` when the command has no pin yet."""
    pin = packaged(SCHEMA_DIR).joinpath(f"{name}.json")
    if not pin.is_file():
        return None
    return json.loads(pin.read_text(encoding="utf-8"))


def _default(value: Any) -> Any:
    """A default as JSON: a callable or an object of the parser is `None`."""
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, list | tuple):
        return [_default(item) for item in value]
    return None


#: The parser's type names, as JSON names them. Any other name is kept.
TYPE_WORDS = {"str": "string", "text": "string", "int": "integer",
              "integer": "integer", "float": "number", "bool": "boolean",
              "boolean": "boolean"}  # fmt: skip


def _type_of(param: Any) -> tuple[str, Any]:
    """The parser's type name of `param` and its choices, on either model.

    Up to typer 0.27 a parameter is click's: `param.type` is a `ParamType`
    with a `name`, and `choices` on a choice. From typer 0.28 it has no
    `type`: `param.type_descriptor` holds the annotation, and `is_choice`
    with `choices` on a choice. Both give the same words here.
    """
    kind = getattr(param, "type", None)
    if kind is not None:
        return kind.name, getattr(kind, "choices", None)
    desc = param.type_descriptor
    if desc.is_choice:
        return "choice", desc.choices
    if desc.is_path:
        return "path", None
    if desc.is_ranged:
        return f"{desc.ranged_type_name} range", None
    if desc.is_list:
        # A repeatable option: the type of one value, as click names it.
        (item, *_) = get_args(desc.annotation) or (str,)
        return getattr(item, "__name__", str(item)), None
    return param.bare_type(), None


def _param(param: Any) -> dict[str, Any]:
    kind = getattr(param, "param_type_name", "option")
    raw, choices = _type_of(param)
    type_name = TYPE_WORDS.get(raw, raw)
    return {
        "name": param.name,
        "kind": kind,
        "flags": [*param.opts, *getattr(param, "secondary_opts", [])],
        "type": "flag" if getattr(param, "is_flag", False) else type_name,
        "choices": list(choices) if choices else None,
        "default": _default(param.default),
        "required": bool(param.required),
        "repeatable": bool(getattr(param, "multiple", False)),
        "help": (getattr(param, "help", None) or "").strip() or None,
    }


def _params(command: Any) -> list[dict[str, Any]]:
    return [
        _param(param)
        for param in command.params
        if not getattr(param, "hidden", False)
    ]


def _summary(command: Any) -> str:
    return next(iter((command.help or "").strip().splitlines()), "")


def walk(group: Any, prefix: tuple[str, ...] = (), section: str | None = None):
    """Every visible command under `group`, groups included, by name."""
    for name, command in sorted(group.commands.items()):
        if command.hidden:
            continue
        path = (*prefix, name)
        panel = getattr(command, "rich_help_panel", None) or section
        yield path, command, panel
        if hasattr(command, "commands"):
            yield from walk(command, path, panel)


def _command(path: tuple[str, ...], command: Any, section: str | None) -> dict:
    pin = schema(schema_name(path))
    group = hasattr(command, "commands")
    return {
        "command": "fs " + " ".join(path),
        "path": list(path),
        "section": section,
        "summary": _summary(command),
        "help": (command.help or "").strip(),
        "group": group,
        "subcommands": sorted(
            name for name, sub in command.commands.items() if not sub.hidden
        )
        if group
        else [],
        "params": _params(command),
        "exit_codes": pin["exit_codes"] if pin else None,
        "output": {key: pin[key] for key in ("answer", "error")} if pin else None,
    }


def document(root: Any) -> dict[str, Any]:
    """The `--json` form: the whole command tree of `root`, and its schemas."""
    return {
        "version": __version__,
        "doc": AGENTS_FILE,
        "exit_codes": EXIT_CODES,
        "options": _params(root),
        "envelope": (schema(ENVELOPE) or {}).get("error"),
        "commands": [_command(*row) for row in walk(root)],
    }
