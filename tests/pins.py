"""The pinned `--json` shapes (#104): made from runs, and checked against them.

Every `runner.invoke(app, [..., "--json", ...])` of the suite goes through
`fits` (the `json_pins` fixture of `conftest.py`). Its object is checked
against the pin of its command, `tests/fixtures/schemas/<command>.json`: a key
that is new, gone or of another type fails the test that ran it. So the write
tests, with their fakes and the write opt-in set, hold the plan and done
objects of each write, and the `AGENTS.md` rows of `test_docs.py` hold the
rest, with no test of their own.

**How a pin is made.** A pin with no file, `{}`, or another `format` than
`PIN_FORMAT` is made again from the runs of the session that meets it: every
object of the command, merged. Every object, at the top or inside, on exit 0
to 2, is `anyOf` its variants: one per set of keys and per value of its
discriminator (`DISCRIMINATORS`). A variant requires each key it has, but a key
that `AGENTS.md` marks optional ("`fs --json logs acme` has `sweep` only
when ..."), so an object that loses a key fits no variant, and an object fits
exactly one. A pin
where one variant's keys are a strict part of another's, with the same
discriminator, is refused (`subsets`). The exit codes are those of the runs
and of every `AGENTS.md` exit row of the command. A test
that writes a pin fails, so a person reads the new file before it is
committed. Run the whole suite twice: the first run writes, the second checks.
A pin with `"format": "hand"` is written by a person and never made again.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

import typer

from fabricsensei.cli import app, hoist_root_options, json_requested
from fabricsensei.core.profiles import RENAMED

PINS = Path(__file__).parent / "fixtures" / "schemas"
AGENTS = (Path(__file__).parent.parent / "AGENTS.md").read_text(encoding="utf-8")
ROOT_GROUP = typer.main.get_command(app)

#: The version of the pin files. Raise it to make every pin again.
PIN_FORMAT = 9
HAND = "hand"

#: The pin of a line with no command, by the root flag it has.
LIST, AGENT_INFO, ENVELOPE = "_list", "_agent-info", "_envelope"

#: Objects whose keys are data (a workspace name, an id, a type, an exit
#: code), not part of the shape. Their values are pinned, their keys not.
#: `detail` of a `fs logs` event has the keys of its action.
MAPS = frozenset(
    {
        "workspace_map", "writes", "stage", "deploy", "type_counts",
        "exit_codes", "dangling_links", "watch", "param_profiles", "detail",
    }
)  # fmt: skip
#: Objects whose inside is pinned elsewhere: the schemas `--agent-info`
#: carries are the pin files themselves.
OPAQUE = frozenset({"output", "envelope"})

ROOT_FLAGS = frozenset({"--json", "--fresh", "--agent-info"})

#: A shape line of `AGENTS.md`, with an optional place inside the object.
SHAPE = re.compile(
    r"^- `fs --json(?P<args>[^`]*)` returns(?: in `(?P<at>[^`]+)`)?: (?P<keys>.+)$",
    re.MULTILINE,
)
#: An exit row of `AGENTS.md`: a command line, the exit code, and when.
EXIT_ROW = re.compile(
    r"^\| `(?P<line>fs[^`]*)` \| `(?P<code>[012])` \| (?P<when>.+?) \|$",
    re.MULTILINE,
)


# -- the schema: made from objects, and checked against them --------------


def kind(value: Any) -> str:
    """The JSON type of `value`."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


#: The keys that tell the variants of an object apart, by the key that holds
#: the object (`None` is the top). The gate's `status` (`planned`, `done`,
#: `failed`, `noop`), the `status` of a Blip refresh (`read`, `unavailable`),
#: and on an exit-2 object the reason in `unanswered`.
DISCRIMINATORS: dict[str | None, tuple[str, ...]] = {
    None: ("status", "unanswered"),
    "refresh": ("status",),
}


#: A line of `AGENTS.md` that marks keys optional: they are in the object of
#: the command only when a flag or a state says so.
#: "on exit `2`" limits the line to the exit-2 object.
OPTIONAL_LINE = re.compile(
    r"`fs --json(?P<args>[^`]*)` (?P<exit>on exit `2` )?"
    r"has (?P<keys>(?:`[a-z_]+`(?:, | and )?)+) only when"
)


def optional_keys(name: str, branch: str) -> frozenset[str]:
    """The keys `AGENTS.md` marks optional for the command, at any depth."""
    return frozenset(
        key
        for row in OPTIONAL_LINE.finditer(AGENTS)
        if command_of(["--json", *shlex.split(row["args"])]) == name
        and (branch == "error" or not row["exit"])
        for key in re.findall(r"`([a-z_]+)`", row["keys"])
    )


def derive(
    value: Any, key: str | None = None, optional: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The schema of one value: its type, and the variant of every object in it.

    An object is `anyOf` its variants. A variant requires each key it has,
    but the ones `AGENTS.md` marks optional, and takes no other, and its
    discriminator holds the one value it was seen with. So an object that
    loses a key, or gains one, fits no variant.
    """
    node: dict[str, Any] = {"type": [kind(value)]}
    if key in OPAQUE:
        return node
    if isinstance(value, dict) and key in MAPS:
        node["additionalProperties"] = merge_all(
            derive(v, None, optional) for v in value.values()
        )
    elif isinstance(value, dict):
        fields = {name: derive(v, name, optional) for name, v in value.items()}
        for name in DISCRIMINATORS.get(key, ()):
            if name == "unanswered" and "error" not in value:
                continue  # a list of data on an answer, a reason on an envelope
            if name in value and isinstance(value[name], str | list):
                fields[name]["enum"] = [value[name]]
        node["anyOf"] = [
            {"additionalProperties": False, "properties": fields,
             "required": sorted(set(value) - optional)}
        ]  # fmt: skip
    elif isinstance(value, list) and value:
        node["items"] = merge_all(derive(item, None, optional) for item in value)
    return node


def signature(variant: dict[str, Any]) -> str:
    """A variant's required keys and the discriminator values it was seen with."""
    fields = variant["properties"]
    held = {name: fields[name]["enum"] for name in fields if "enum" in fields[name]}
    return json.dumps([variant["required"], held], sort_keys=True)


def merge(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
    """One schema that both take. Objects keep each variant they were seen in:
    two runs merge into one variant only when they have the same keys and the
    same discriminator values."""
    if not a:
        return b or {}
    if not b:
        return a
    node: dict[str, Any] = {"type": sorted({*a["type"], *b["type"]})}
    if "enum" in a or "enum" in b:
        values = [*a.get("enum", []), *b.get("enum", [])]
        node["enum"] = sorted({json.dumps(v): v for v in values}.values(), key=str)
    if a.get("anyOf") or b.get("anyOf"):
        variants = {signature(v): v for v in a.get("anyOf", [])}
        for variant in b.get("anyOf", []):
            held = variants.get(signature(variant))
            if held is None:
                variants[signature(variant)] = variant
                continue
            names = {*held["properties"], *variant["properties"]}
            variants[signature(variant)] = {
                **held,
                "properties": {
                    name: merge(
                        held["properties"].get(name), variant["properties"].get(name)
                    )
                    for name in sorted(names)
                },
            }
        node["anyOf"] = [variants[name] for name in sorted(variants)]
    if isinstance(a.get("additionalProperties"), dict) or isinstance(
        b.get("additionalProperties"), dict
    ):
        node["additionalProperties"] = merge(
            a.get("additionalProperties") or None,
            b.get("additionalProperties") or None,
        )
    if a.get("items") or b.get("items"):
        node["items"] = merge(a.get("items"), b.get("items"))
    return node


def subsets(node: dict[str, Any] | None, where: str = "") -> list[str]:
    """Places where one variant's keys are a strict part of another's, with
    the same discriminator values: there an object that loses a key would fit
    the smaller variant. A pin with one is refused."""
    found: list[str] = []
    if not isinstance(node, dict):
        return found
    variants = node.get("anyOf", [])
    for small in variants:
        for big in variants:
            keys = set(small["required"])
            same = all(
                big["properties"].get(name, {}).get("enum") == field["enum"]
                for name, field in small["properties"].items()
                if "enum" in field
            )
            if same and keys < set(big["required"]):
                gone = sorted(set(big["required"]) - keys)
                found.append(f"{where or 'top'}: {gone} can go")
    for variant in variants:
        for name, field in variant["properties"].items():
            found += subsets(field, f"{where}.{name}")
    found += subsets(node.get("items"), f"{where}[]")
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        found += subsets(extra, f"{where}.<key>")
    return sorted(set(found))


def merge_all(schemas: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for schema in schemas:
        out = merge(out, schema)
    return out


def check(value: Any, schema: dict[str, Any] | None, where: str = "") -> list[str]:
    """What in `value` the schema does not take. Empty means it fits."""
    if not schema:
        return []
    got, types = kind(value), schema.get("type", [kind(value)])
    if got not in types and not (got == "integer" and "number" in types):
        return [f"{where or 'top'}: {got}, the pin says {types}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where or 'top'}: {value!r}, the pin says one of {schema['enum']}"]
    if isinstance(value, dict) and schema.get("anyOf"):
        tries = [check(value, variant, where) for variant in schema["anyOf"]]
        fits = sum(1 for tried in tries if not tried)
        if fits == 1:
            return []
        if fits > 1:
            return [f"{where or 'top'}: fits {fits} variants, not one"]
        return min(tries, key=len)
    problems: list[str] = []
    if isinstance(value, dict):
        fields = schema.get("properties")
        extra = schema.get("additionalProperties", True)
        if fields is not None:
            for name in sorted(set(schema.get("required", [])) - set(value)):
                problems.append(f"{where}.{name}: missing")
            for name, item in value.items():
                if name in fields:
                    problems += check(item, fields[name], f"{where}.{name}")
                elif extra is False:
                    problems.append(f"{where}.{name}: a key the pin does not have")
        if isinstance(extra, dict):
            for name, item in value.items():
                problems += check(item, extra, f"{where}.<{name}>")
    if isinstance(value, list):
        for item in value:
            problems += check(item, schema.get("items"), f"{where}[]")
    return problems


# -- which pin a line is checked against ----------------------------------


def schema_name(path: tuple[str, ...]) -> str:
    return "_".join(path)


def command_of(args: list[str]) -> str:
    """The pin of a command line (without `fs`), as the parser finds it."""
    hoisted = hoist_root_options(list(args))
    words: list[str] = []
    index = 0
    while index < len(hoisted):
        if hoisted[index] in ROOT_FLAGS or hoisted[index].startswith("--profile="):
            index += 1
        elif hoisted[index] in ("--profile", "-p"):
            index += 2
        else:
            words = hoisted[index:]
            break
    if "--agent-info" in hoisted[:index]:
        return AGENT_INFO
    if not words:
        return LIST
    name = words[0]
    if name.startswith("-") or name.partition("/")[0] in RENAMED:
        return LIST  # refused by the root group: `fs --nope`, `fs watch`
    if name not in ROOT_GROUP.commands:
        return "blip"  # `fs acme` is `fs blip acme`
    command = ROOT_GROUP.commands[name]
    if not hasattr(command, "commands"):
        return name
    rest = [word for word in words[1:] if not word.startswith("-")]
    if rest and rest[0] in command.commands:
        return schema_name((name, rest[0]))
    if rest and name == "schedule":
        return schema_name((name, "show"))  # `fs schedule a/b`
    return name


def doc_codes(name: str) -> set[int]:
    """The exit codes every `AGENTS.md` row of the command states."""
    return {
        int(row["code"])
        for row in EXIT_ROW.finditer(AGENTS)
        if command_of(shlex.split(row["line"])[1:]) == name
    }


def doc_answers(name: str) -> list[set[str]]:
    """The top-level keys of each `AGENTS.md` shape line of the command that
    states an answer (an object with no `error`), `schema_version` added."""
    stated = []
    for row in SHAPE.finditer(AGENTS):
        keys = set(re.findall(r"`([^`]+)`", row["keys"]))
        line = ["--json", *shlex.split(row["args"])]
        if not row["at"] and "error" not in keys and command_of(line) == name:
            stated.append(keys | {"schema_version"})
    return stated


# -- the pin files --------------------------------------------------------


def pin_path(name: str) -> Path:
    return PINS / f"{name}.json"


def load(name: str) -> dict[str, Any] | None:
    """The pin, or `None` when it is to be made: no file, `{}`, an old format."""
    path = pin_path(name)
    if not path.is_file():
        return None
    pin = json.loads(path.read_text(encoding="utf-8"))
    if not pin or pin.get("format") not in (PIN_FORMAT, HAND):
        return None
    return pin


#: The pins this session made. Each run of the command merges into it.
WRITTEN: set[str] = set()
#: The pins the running test wrote. The test fails at its end when any.
PINNED_NOW: set[str] = set()


def write(name: str, code: int, body: dict[str, Any]) -> None:
    pin = load(name) if name in WRITTEN else None
    pin = pin or {
        "answer": None,
        "command": None if name.startswith("_") else "fs " + name.replace("_", " "),
        "error": None,
        "exit_codes": sorted(doc_codes(name)),
        "format": PIN_FORMAT,
    }
    branch = "error" if code == 2 else "answer"
    pin[branch] = merge(pin[branch], derive(body, None, optional_keys(name, branch)))
    pin["exit_codes"] = sorted({*pin["exit_codes"], code})
    pin_path(name).write_text(
        json.dumps(pin, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    WRITTEN.add(name)


def nodes(node: Any, place: str = ""):
    """Every schema node under `node`, with its place: `rows[].refresh`."""
    if not isinstance(node, dict):
        return
    yield place, node
    for variant in node.get("anyOf", []):
        yield from nodes(variant, place)
    for name, child in (node.get("properties") or {}).items():
        yield from nodes(child, f"{place}.{name}")
    yield from nodes(node.get("additionalProperties"), f"{place}.<key>")
    yield from nodes(node.get("items"), f"{place}[]")


def untyped(node: dict[str, Any]) -> str:
    """`items` or `additionalProperties` when the node has no shape there."""
    if "array" in node.get("type", []) and not node.get("items"):
        return "items"
    if node.get("additionalProperties") == {}:
        return "additionalProperties"
    return ""


def fill_written() -> None:
    """End of a session that made pins: a list seen only empty, or a map seen
    only empty, takes the shape that the same place (`sweep.workspaces`) has
    in another run, of this command or of another. A place no run filled
    stays empty, and `test_every_command_has_a_full_pin` names it."""
    files = {
        path.stem: json.loads(path.read_text("utf-8")) for path in PINS.glob("*.json")
    }
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for pin in files.values():
        for side in ("answer", "error"):
            for place, node in nodes(pin.get(side)):
                for field in ("items", "additionalProperties"):
                    if isinstance(node.get(field), dict) and node[field]:
                        old = seen.get((place, field))
                        seen[(place, field)] = merge(old, node[field])
    for name in sorted(WRITTEN):
        pin = files[name]
        for side in ("answer", "error"):
            for place, node in nodes(pin.get(side)):
                field = untyped(node)
                # The same place, else the longest place it ends with: the
                # profile rows of `clients list` are the object of `clients show`.
                found = [p for p, f in seen if f == field and place.endswith(p) and p]
                if field and found:
                    node[field] = seen[(max(found, key=len), field)]
        pin_path(name).write_text(
            json.dumps(pin, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def fits(args: list[str], code: int, stdout: str) -> None:
    """Check one `--json` run against the pin of its command, or make the pin."""
    if code not in (0, 1, 2) or not json_requested(list(args)):
        return
    try:
        body = json.loads(stdout)
    except ValueError:
        return  # a run that wrote no object is held by its own test
    if not isinstance(body, dict):
        return
    name = command_of(list(args))
    pin = load(name)
    if name in WRITTEN or pin is None:
        # The test runs on, so each run of it is merged; it fails at its end.
        write(name, code, body)
        PINNED_NOW.add(pin_path(name).name)
        return
    problems: list[str] = []
    if code not in pin["exit_codes"]:
        problems.append(f"exit {code}: the pin says {pin['exit_codes']}")
    branch = pin["error" if code == 2 else "answer"]
    if not branch:
        problems.append(f"no pin for exit {code}: make the file {{}} to pin it")
    problems += check(body, branch)
    if code == 2:
        problems += check(body, load(ENVELOPE)["error"])
    assert problems == [], f"fs {shlex.join(args)} does not fit {name}.json: {problems}"
