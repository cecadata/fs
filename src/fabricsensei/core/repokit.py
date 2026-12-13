"""The repo kit of `fs repo init` (#275): local files only, no tenant call.

`plan_kit` reads a repo folder and says, for each file of the kit, what it
would do: `create`, `append` (the fs block onto a file that is there), `merge`
(the fs rules into an agent settings file that is there), `overwrite` (only
with `--overwrite`), or `skip`, with one sentence of why. `write_kit` writes
that plan and nothing else. A plan reads no network and runs no command but a
local `git` read (`rev-parse`, `ls-files --eol`), with the safe options of
`core/deploy/git.py`.

**The pieces, each one skippable.**

- The agent context, always: the repo `AGENTS.md` (the fs block, between two
  marks) and the agent file `IMPORT_FILE` that imports it with one line.
- Git, when the folder is in a git repo and `--no-git` is not given: a
  `.gitignore` block for the files Power BI Desktop keeps on one machine, and
  a `.gitattributes` block only after the line endings the repo already uses
  are read. An LF repo gets `text eol=lf`. A repo that keeps CRLF gets
  `-text`: git keeps every byte as it is, and CRLF is never forced on an LF
  repo, nor LF on a CRLF one. Mixed line endings get no rule.
- Deploy, unless `--no-deploy`: a `parameter.yml` with one entry for each
  model parameter (`IsParameterQuery=true`) whose value is a text literal in
  `expressions.tmdl`. Envs `dev` (the literal) and `prod` (left for the person
  to fill in, so a prod deploy refuses until it is). The same shape as the
  `find_replace` list of fabric-cicd; not tested against fabric-cicd.
- Agent settings, unless `--no-settings`: the fs `ask` rules of `AGENTS.md`
  "Who gates an agent", `allow` rules for the reads of the daily check, and
  `deny` rules on edits of the files Power BI Desktop owns. Merged into a file
  that is there; a file that is not a JSON object is left as it is.
- `--monitor-only` writes the agent context and nothing else.

**Never a silent overwrite.** A file that is there is changed only by an fs
block or by a merge, and a block that differs from this version's text is
replaced only with `--overwrite`. A symlink is never written through.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fabricsensei.core.deploy import datasource
from fabricsensei.core.deploy import git as deploy_git
from fabricsensei.core.deploy import params as params_core
from fabricsensei.core.writes.params import secret_name

#: The files of the kit, by their path from the repo root.
AGENTS_FILE = "AGENTS.md"
#: The agent file that imports `AGENTS.md`: product text, the agent's name.
IMPORT_FILE = "CLAUDE.md"
#: The agent settings file the kit merges into: product text, as above.
SETTINGS_FILE = ".claude/settings.json"
GITIGNORE = ".gitignore"
GITATTRIBUTES = ".gitattributes"
PARAMETER_FILE = params_core.PARAMETER_FILE

#: The line of `IMPORT_FILE`.
IMPORT_LINE = f"@{AGENTS_FILE}"

#: The actions of a file row.
CREATE, APPEND, MERGE = "create", "append", "merge"
OVERWRITE, SKIP = "overwrite", "skip"
WRITES = frozenset({CREATE, APPEND, MERGE, OVERWRITE})

#: The marks around the fs block of a file fs does not own whole.
MD_START = "<!-- fs repo init: start -->"
MD_END = "<!-- fs repo init: end -->"
HASH_START = "# >>> fs repo init >>>"
HASH_END = "# <<< fs repo init <<<"

#: The files Power BI Desktop keeps on one machine, and a PBIX export.
GITIGNORE_LINES = (
    "# Power BI Desktop: files that stay on one machine",
    "**/.pbi/localSettings.json",
    "**/.pbi/cache.abf",
    "*.pbix",
)

#: The PBIP text files whose line endings are read and ruled.
EOL_PATTERNS = (
    "*.tmdl",
    "*.pbir",
    "*.pbism",
    "*.pbip",
    ".platform",
    "**/*.SemanticModel/**/*.json",
    "**/*.Report/**/*.json",
)
_EOL_SUFFIXES = (".tmdl", ".pbir", ".pbism", ".pbip")
#: How deep the files on disk are read: a visual of a report is 6 down.
_DISK_DEPTH = 8

#: The write commands of `AGENTS.md` "Writes", each a rule with and without
#: `--json` before it.
WRITE_COMMANDS = (
    "clients edit", "clients add", "clients link", "sql-sync", "refresh run",
    "run", "cancel", "rebind", "git commit", "git update", "pipeline",
    "params", "takeover", "access", "schedule set", "deploy",
)  # fmt: skip
#: The groups of a two-word write command. `fs` reads a root option at any
#: place on the line, so one can stand between a group and its command
#: (`fs refresh --json run`): an option right after the group waits.
_WRITE_GROUPS = ("clients", "refresh", "git", "schedule")
#: A line with a root option before the command, other than one `--json`,
#: waits whatever the command is. A bare `*` with no space before it: `-p*`
#: holds `-pacme`, and `--profile*` holds `--profile=acme`.
_ROOT_STARTS = ("--fresh*", "--profile*", "-p*", "-- *")
#: The second name `fs` installs under (`[project.scripts]`). The kit allows
#: no read of it, so every line of it waits.
ALIAS = "fabric-sensei"

#: The `ask` rules of `AGENTS.md` "Who gates an agent", in its order. A test
#: holds that both lists are the same, and that each write command waits with
#: any root option before it, under either name.
ASK_RULES = (
    *(
        rule
        for command in WRITE_COMMANDS
        for rule in (f"Bash(fs {command}:*)", f"Bash(fs --json {command}:*)")
    ),
    *(
        rule
        for group in _WRITE_GROUPS
        for rule in (f"Bash(fs {group} -*)", f"Bash(fs --json {group} -*)")
    ),
    *(f"Bash(fs {start})" for start in _ROOT_STARTS),
    *(f"Bash(fs --json {start})" for start in ("--json*", *_ROOT_STARTS)),
    f"Bash({ALIAS}:*)",
    # Every client of the machine, by name: not a read of this repo's client.
    "Bash(fs clients list:*)",
    "Bash(fs --json clients list:*)",
    "Edit(**/profiles.yml)",
    "Write(**/profiles.yml)",
)

#: The reads that name a client in their scope (`acme`, `acme/prod/Sales`).
SCOPED_READS = ("blip", "why", "show", "refresh history")

#: The reads that need no client: they read no tenant.
UNSCOPED_ALLOW = (
    "Bash(fs --json version)",
    "Bash(fs --json selftest)",
    "Bash(fs --agent-info:*)",
    "Bash(fs --json --agent-info:*)",
)


def allow_rules(client: str | None) -> tuple[str, ...]:
    """The reads of the daily check, for the one client of this repo: they
    spend budget, change nothing. Each rule names the client, so an agent in
    this repo reads no other client without the person. With no client there
    is no client read to allow. `logs` is not one: `fs logs --export` writes
    a file, and a rule that matches the start of a line cannot keep `--export`
    out."""
    if not client:
        return UNSCOPED_ALLOW
    scoped = tuple(
        rule
        for command in SCOPED_READS
        for rule in (
            f"Bash(fs --json {command} {client})",
            f"Bash(fs --json {command} {client} *)",
            f"Bash(fs --json {command} {client}/*)",
        )
    )
    return (*scoped, f"Bash(fs --json clients show {client})", *UNSCOPED_ALLOW)


#: The allow rules an older `fs repo init` wrote: one for every client. A kit
#: made again takes them out and keeps the person's own rules.
LEGACY_ALLOW = tuple(
    f"Bash(fs --json {command}:*)"
    for command in (
        "blip", "why", "show", "refresh history", "clients list",
        "clients show", "selftest", "version", "logs",
    )
)  # fmt: skip

#: The files Power BI Desktop owns: an agent's file tools never edit them.
OWNED_BY_DESKTOP = ("**/*.pbip", "**/*.pbir", "**/.platform", "**/diagramLayout.json")
DENY_RULES = tuple(
    f"{tool}({pattern})" for pattern in OWNED_BY_DESKTOP for tool in ("Edit", "Write")
)

#: The client placeholder of the template when no `--client` is given.
NO_CLIENT = "<client>"

_TEMPLATE = Path(__file__).with_name("repo_kit.md")
_IF = re.compile(r"^<!-- if (\w+) -->$")
_END = "<!-- end -->"


class KitError(ValueError):
    """The repo folder cannot be read or written."""


@dataclass(frozen=True)
class Options:
    """What the person asked for. `monitor_only` wins over the others."""

    deploy: bool = True
    git: bool = True
    settings: bool = True
    monitor_only: bool = False
    overwrite: bool = False
    client: str | None = None
    #: The folder is not linked to `client` yet: the next step links it.
    link: bool = False


@dataclass(frozen=True)
class FileRow:
    """One file of the kit: what fs does with it, and why.

    `attention` marks a file fs left as it is for a reason the person should
    read (a block that differs, mixed line endings, a file that is no JSON).
    """

    path: str
    action: str
    why: str
    attention: bool = False
    content: bytes | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "action": self.action,
            "why": self.why,
            "attention": self.attention,
        }


@dataclass(frozen=True)
class Parameter:
    """One model parameter of `expressions.tmdl`, and whether it is an entry."""

    model: str
    name: str
    file: str
    entry: bool
    why: str
    find: str = field(default="", repr=False, compare=False)
    value: str = field(default="", repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "name": self.name,
            "file": self.file,
            "entry": self.entry,
            "why": self.why,
        }


@dataclass(frozen=True)
class KitPlan:
    """The plan of one run. `git_repo` is whether the folder is in a repo."""

    root: Path
    options: Options
    git_repo: bool
    files: tuple[FileRow, ...]
    parameters: tuple[Parameter, ...] = ()

    @property
    def pieces(self) -> dict[str, bool]:
        """The pieces this run covers, after `--monitor-only`."""
        monitor = self.options.monitor_only
        return {
            "agents": True,
            "git": self.options.git and not monitor and self.git_repo,
            "deploy": self.options.deploy and not monitor,
            "settings": self.options.settings and not monitor,
        }


# -- reading the repo ------------------------------------------------------


Runner = Callable[..., Any]


def _git_toplevel(root: Path, run: Runner) -> Path | None:
    code, out = deploy_git._git(run, root, "rev-parse", "--show-toplevel")
    if code != 0 or not out.strip():
        return None
    return Path(out.strip())


def _is_eol_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name == ".platform" or name.endswith(_EOL_SUFFIXES):
        return True
    return name.endswith(".json") and (".SemanticModel/" in path or ".Report/" in path)


@dataclass(frozen=True)
class Endings:
    """Line endings of the PBIP text files: where they were read, and counts."""

    source: str
    lf: int = 0
    crlf: int = 0
    mixed: int = 0


def _index_endings(root: Path, run: Runner) -> Endings | None:
    """The line endings git holds in its index for the PBIP text files under
    `root`. `None` when git cannot say, or holds no such file."""
    code, out = deploy_git._git(run, root, "ls-files", "--eol", "-z", "--", ".")
    if code != 0:
        return None
    counts = {"lf": 0, "crlf": 0, "mixed": 0}
    for entry in out.split("\0"):
        head, tab, path = entry.partition("\t")
        if not tab or not _is_eol_file(path):
            continue
        index = head.split()[0] if head.split() else ""
        kind = index.removeprefix("i/")
        if kind in counts:
            counts[kind] += 1
    if not any(counts.values()):
        return None
    return Endings("the git index holds", **counts)


def _disk_endings(root: Path) -> Endings:
    """The line endings of the PBIP text files on disk, for a repo whose index
    holds none of them yet."""
    counts = {"lf": 0, "crlf": 0, "mixed": 0}
    for path in _walk(root):
        relative = path.relative_to(root).as_posix()
        if not _is_eol_file(relative):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        crlf = data.count(b"\r\n")
        lf = data.count(b"\n") - crlf
        if crlf and lf:
            counts["mixed"] += 1
        elif crlf:
            counts["crlf"] += 1
        elif lf:
            counts["lf"] += 1
    return Endings("the files on disk hold", **counts)


def _walk(root: Path) -> Iterator[Path]:
    """Every regular file under `root`, four folders down, no link followed,
    no dot folder but the item folders' own files."""

    def visit(folder: Path, depth: int) -> Iterator[Path]:
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_file():
                yield entry
            elif entry.is_dir() and depth < _DISK_DEPTH:
                if entry.name in params_core.SKIP_DIRS:
                    continue
                if entry.name.startswith(".") and depth == 0:
                    continue
                yield from visit(entry, depth + 1)

    yield from visit(root, 0)


def _parameters(root: Path) -> tuple[Parameter, ...]:
    """Every model parameter of every `expressions.tmdl` of the repo."""
    try:
        items = params_core.deployable_items(root)
    except params_core.ParamsError as exc:
        raise KitError(str(exc)) from None
    found: list[Parameter] = []
    for item in items:
        if item.type != "SemanticModel":
            continue
        relative = f"{item.folder}/definition/expressions.tmdl"
        path = root / relative
        # A link on the way (`definition/` itself too) reads outside the repo.
        if not contained(root, relative) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            found.append(Parameter(item.name, "", relative, False, "not UTF-8 text"))
            continue
        for source in datasource._tmdl_sources(relative, text):
            value = datasource._parameter_value(source)
            if value is None:
                continue
            name = source.owner.removeprefix("expression ")
            found.append(_parameter(item.name, name, relative, value, text))
    return tuple(found)


def _parameter(model: str, name: str, file: str, value: str, text: str) -> Parameter:
    """One parameter as an entry, or the reason it is none."""
    # A secret's value never goes into a file of the repo.
    if secret_name(name):
        return Parameter(model, name, file, False, "its name is a secret's: no copy")
    if not re.fullmatch(r'"(?:[^"]|"")*"', value):
        return Parameter(model, name, file, False, "its value is not a text literal")
    inner = value[1:-1]
    quoted = "'" + name.replace("'", "''") + "'"
    names = [re.escape(name)] if re.fullmatch(r"[A-Za-z_]\w*", name) else []
    names.append(re.escape(quoted))
    find = ""
    for spelled in names:
        candidate = rf'expression\s+{spelled}\s*=\s*"({re.escape(inner)})"'
        if len(re.findall(candidate, text)) == 1:
            find = candidate
            break
    if not find:
        return Parameter(model, name, file, False, "its line was not found once")
    if params_core.too_costly(find):  # pragma: no cover - re.escape has none
        return Parameter(model, name, file, False, "its pattern is too costly")
    return Parameter(model, name, file, True, "dev value read", find=find, value=inner)


# -- the texts -------------------------------------------------------------


def render_template(*, client: str | None, deploy: bool, git: bool) -> str:
    """The repo `AGENTS.md` block: the template with its sections chosen."""
    flags = {"deploy": deploy, "git": git, "nogit": not git}
    stack: list[bool] = []
    out: list[str] = []
    for line in _TEMPLATE.read_text(encoding="utf-8").splitlines():
        opened = _IF.match(line.strip())
        if opened:
            stack.append(flags[opened[1]])
            continue
        if line.strip() == _END:
            stack.pop()
            continue
        if all(stack):
            out.append(line)
    text = "\n".join(out).replace("{client}", client or NO_CLIENT)
    # A section left out leaves a blank run: one blank line at most.
    text = re.sub(r"\n{3,}", "\n\n", text).strip("\n")
    # The steps of a list stay numbered from 1 when a step was left out.
    return _renumber(text) + "\n"


def _renumber(text: str) -> str:
    lines = text.split("\n")
    number = 0
    for index, line in enumerate(lines):
        found = re.match(r"^(\d+)\. ", line)
        if found:
            number += 1
            lines[index] = f"{number}. {line[found.end() :]}"
        elif line.strip() and not line.startswith(" "):
            number = 0
    return "\n".join(lines)


def _title_and_body(text: str) -> tuple[str, str]:
    title, _, body = text.partition("\n")
    return title, body.lstrip("\n")


def agents_block(text: str) -> str:
    """The marked block of `AGENTS.md`: the template without its title."""
    _, body = _title_and_body(text)
    return f"{MD_START}\n{body.rstrip()}\n{MD_END}\n"


def agents_file(text: str) -> str:
    title, _ = _title_and_body(text)
    return f"{title}\n\n{agents_block(text)}"


def hash_block(lines: tuple[str, ...] | list[str]) -> str:
    return "\n".join((HASH_START, *lines, HASH_END)) + "\n"


def _q(value: str) -> str:
    """A YAML scalar in double quotes: a JSON string is one."""
    return json.dumps(value, ensure_ascii=False)


def parameter_yaml(parameters: tuple[Parameter, ...]) -> str:
    """`parameter.yml` for the entries of `parameters`."""
    lines = [
        "# parameter.yml: written by fs repo init.",
        "# One entry for each model parameter. The repo keeps the dev value, and",
        "# fs deploy swaps in the value of the target's env on a copy.",
        "# Fill in each prod value, then remove the # before prod: until then, a",
        "# prod deploy refuses the entry.",
        "# The same shape as the find_replace list of fabric-cicd (not tested",
        "# against fabric-cicd itself).",
        "find_replace:",
    ]
    for parameter in parameters:
        if not parameter.entry:
            continue
        model = parameter.model
        lines += [
            # Quoted: a name with a line break stays on its comment line.
            f"  # {_q(model)}: parameter {_q(parameter.name)}",
            "  - find_value: '" + parameter.find.replace("'", "''") + "'",
            '    is_regex: "true"',
            "    item_type: SemanticModel",
            f"    item_name: {_q(model)}",
            f"    file_path: {_q(parameter.file)}",
            "    replace_value:",
            f"      dev: {_q(parameter.value)}",
            '      # prod: ""',
        ]
    return "\n".join(lines) + "\n"


# -- one file --------------------------------------------------------------


def _endings_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _block_row(
    relative: str,
    path: Path,
    block: str,
    whole: str,
    marks: tuple[str, str],
    *,
    overwrite: bool,
    what: str,
    append_ok: bool = True,
) -> FileRow:
    """A file that holds an fs block: create it, add the block, or replace a
    block that differs (only with `--overwrite`)."""
    if path.is_symlink():
        return FileRow(relative, SKIP, "a symlink: fs writes no link", True)
    if not path.exists():
        return FileRow(relative, CREATE, what, content=whole.encode())
    text = _read(path)
    if text is None:
        return FileRow(relative, SKIP, "not UTF-8 text: fs leaves it as it is", True)
    newline = _endings_of(text)
    ours = block.replace("\n", newline)
    start, end = marks
    head, mark, rest = text.partition(start)
    if mark:
        current, closed, tail = rest.partition(end)
        if not closed:
            return FileRow(relative, SKIP, "its fs block has no end mark", True)
        if f"{start}{current}{end}" == ours.rstrip("\r\n"):
            return FileRow(relative, SKIP, "the fs block is current")
        if not overwrite:
            return FileRow(
                relative, SKIP, "its fs block differs: --overwrite replaces it", True
            )
        new = head + ours.rstrip("\r\n") + tail
        return FileRow(
            relative, OVERWRITE, "the fs block, replaced", content=new.encode()
        )
    if not append_ok and not overwrite:
        return FileRow(
            relative, SKIP, "there, with no fs block: --overwrite adds it", True
        )
    joint = "" if not text or text.endswith(newline) else newline
    gap = newline if text.strip() else ""
    new = text + joint + gap + ours
    return FileRow(
        relative, APPEND, f"the fs block, added: {what}", content=new.encode()
    )


def _import_row(root: Path) -> FileRow:
    path = root / IMPORT_FILE
    if path.is_symlink():
        return FileRow(IMPORT_FILE, SKIP, "a symlink: fs writes no link", True)
    if not path.exists():
        return FileRow(
            IMPORT_FILE, CREATE, f"one line: {IMPORT_LINE}",
            content=f"{IMPORT_LINE}\n".encode(),
        )  # fmt: skip
    text = _read(path)
    if text is None:
        return FileRow(IMPORT_FILE, SKIP, "not UTF-8 text: fs leaves it", True)
    if any(line.strip() == IMPORT_LINE for line in text.splitlines()):
        return FileRow(IMPORT_FILE, SKIP, f"it imports {AGENTS_FILE} already")
    newline = _endings_of(text)
    joint = "" if not text or text.endswith(newline) else newline
    new = f"{text}{joint}{IMPORT_LINE}{newline}"
    return FileRow(
        IMPORT_FILE, APPEND, f"the line {IMPORT_LINE}, added", content=new.encode()
    )


def _gitattributes_row(root: Path, options: Options, run: Runner) -> FileRow:
    endings = _index_endings(root, run) or _disk_endings(root)
    if endings.mixed or (endings.lf and endings.crlf):
        why = (
            f"mixed line endings, as {endings.source} them ({endings.crlf} CRLF, "
            f"{endings.lf} LF, {endings.mixed} mixed): fs writes no rule"
        )
        return FileRow(GITATTRIBUTES, SKIP, why, True)
    if endings.lf:
        rule, what = "text eol=lf", f"LF, as {endings.source}"
    elif endings.crlf:
        rule, what = "-text", f"CRLF kept byte for byte, as {endings.source}"
    else:
        return FileRow(
            GITATTRIBUTES, SKIP, "no PBIP text file yet: line endings unknown"
        )
    lines = ["# Power BI project files: line endings as this repo keeps them"]
    lines += [f"{pattern} {rule}" for pattern in EOL_PATTERNS]
    block = hash_block(lines)
    return _block_row(
        GITATTRIBUTES, root / GITATTRIBUTES, block, block,
        (HASH_START, HASH_END), overwrite=options.overwrite, what=what,
        append_ok=False,
    )  # fmt: skip


def _parameter_row(
    root: Path, options: Options, parameters: tuple[Parameter, ...]
) -> FileRow:
    entries = [p for p in parameters if p.entry]
    there = [name for name in params_core.PARAMETER_PATHS if (root / name).exists()
             or (root / name).is_symlink()]  # fmt: skip
    relative = there[0] if there else PARAMETER_FILE
    if not entries:
        why = "no model parameter with a text literal in expressions.tmdl"
        return FileRow(relative, SKIP, why)
    what = f"{len(entries)} parameter(s), envs dev and prod: fill in prod"
    content = parameter_yaml(parameters).encode()
    if len(there) > 1:
        return FileRow(relative, SKIP, "two parameter files: fs deploy refuses both",
                       True)  # fmt: skip
    path = root / relative
    if path.is_symlink() or not contained(root, relative):
        return FileRow(relative, SKIP, "a symlink: fs writes no link", True)
    if not there:
        return FileRow(relative, CREATE, what, content=content)
    if _read(path) == content.decode():
        return FileRow(relative, SKIP, "current")
    if not options.overwrite:
        return FileRow(relative, SKIP, "there: --overwrite replaces it", True)
    return FileRow(relative, OVERWRITE, what, content=content)


def settings_rules(client: str | None = None) -> dict[str, tuple[str, ...]]:
    return {"allow": allow_rules(client), "ask": ASK_RULES, "deny": DENY_RULES}


class _TwiceError(ValueError):
    """A JSON object holds one key twice."""


def _no_twice(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _TwiceError
    return dict(pairs)


def _settings_row(root: Path, client: str | None = None) -> FileRow:
    path = root / SETTINGS_FILE
    if path.is_symlink() or (root / SETTINGS_FILE).parent.is_symlink():
        return FileRow(SETTINGS_FILE, SKIP, "a symlink: fs writes no link", True)
    rules = settings_rules(client)
    counts = ", ".join(f"{len(v)} {k}" for k, v in rules.items())
    if not path.exists():
        body = {"permissions": {key: list(value) for key, value in rules.items()}}
        content = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
        return FileRow(SETTINGS_FILE, CREATE, f"fs rules: {counts}",
                       content=content.encode("utf-8"))  # fmt: skip
    text = _read(path)
    try:
        document = (
            json.loads(text, object_pairs_hook=_no_twice) if text is not None else None
        )
    except _TwiceError:
        return FileRow(
            SETTINGS_FILE, SKIP, "a key is there twice: a merge would drop one, so "
            "fs leaves it", True,
        )  # fmt: skip
    except ValueError:
        document = None
    permissions = (
        document.get("permissions", {}) if isinstance(document, dict) else None
    )
    if not isinstance(permissions, dict) or any(
        not isinstance(permissions.get(key, []), list) for key in rules
    ):
        return FileRow(
            SETTINGS_FILE, SKIP, "not a JSON object of permission lists: fs leaves it",
            True,
        )  # fmt: skip
    assert isinstance(document, dict)
    added: dict[str, int] = {}
    merged = dict(permissions)
    # The broad allow rules of an older kit go: each one reads every client.
    # The person's own rules stay as they are.
    allow_had = list(permissions.get("allow", []))
    kept = [rule for rule in allow_had if rule not in LEGACY_ALLOW]
    removed = len(allow_had) - len(kept)
    if removed:
        merged["allow"] = kept
    for key, wanted in rules.items():
        have = list(merged.get(key, []))
        missing = [rule for rule in wanted if rule not in have]
        if missing:
            merged[key] = have + missing
            added[key] = len(missing)
    if not added and not removed:
        return FileRow(SETTINGS_FILE, SKIP, "every fs rule is there")
    new = {**document, "permissions": merged}
    changes = []
    if added:
        changes.append("added: " + ", ".join(f"{n} {k}" for k, n in added.items()))
    if removed:
        changes.append(f"removed: {removed} old allow rule(s) for every client")
    what = "; ".join(changes) + "; the file is written again as JSON, indent 2"
    content = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
    return FileRow(SETTINGS_FILE, MERGE, what, content=content.encode())


def _skipped(path: str, why: str) -> FileRow:
    return FileRow(path, SKIP, why)


# -- the plan and the write ------------------------------------------------


def plan_kit(
    root: Path | str, options: Options, run: Runner = subprocess.run
) -> KitPlan:
    """What `fs repo init` would write in `root`. Reads, writes nothing."""
    folder = Path(root)
    if not folder.is_dir():
        raise KitError(f"no folder at {folder}")
    folder = folder.resolve()
    git_repo = _git_toplevel(folder, run) is not None
    monitor = options.monitor_only
    deploy = options.deploy and not monitor
    # The text knows git whenever the repo has it and the person keeps it.
    git_text = options.git and git_repo
    template = render_template(client=options.client, deploy=deploy, git=git_text)
    rows = [
        _block_row(
            AGENTS_FILE, folder / AGENTS_FILE, agents_block(template),
            agents_file(template), (MD_START, MD_END), overwrite=options.overwrite,
            what="the agent contract of this repo",
        ),
        _import_row(folder),
    ]  # fmt: skip
    if monitor:
        reason = "--monitor-only"
    elif not options.git:
        reason = "--no-git"
    elif not git_repo:
        reason = "no git repo"
    else:
        reason = ""
    if reason:
        rows += [_skipped(GITIGNORE, reason), _skipped(GITATTRIBUTES, reason)]
    else:
        block = hash_block(GITIGNORE_LINES)
        rows.append(
            _block_row(
                GITIGNORE, folder / GITIGNORE, block, block, (HASH_START, HASH_END),
                overwrite=options.overwrite,
                what="Desktop files that stay on one machine",
            )
        )  # fmt: skip
        rows.append(_gitattributes_row(folder, options, run))
    parameters: tuple[Parameter, ...] = ()
    if deploy:
        parameters = _parameters(folder)
        rows.append(_parameter_row(folder, options, parameters))
    else:
        rows.append(
            _skipped(PARAMETER_FILE, "--monitor-only" if monitor else "--no-deploy")
        )
    if options.settings and not monitor:
        rows.append(_settings_row(folder, options.client))
    else:
        rows.append(
            _skipped(SETTINGS_FILE, "--monitor-only" if monitor else "--no-settings")
        )
    kept = tuple(_contain(folder, row) for row in rows)
    return KitPlan(folder, options, git_repo, kept, parameters)


#: Why a file whose path leaves the repo folder is not written.
OUTSIDE = "its path goes through a symlink or leaves the repo folder: fs writes no link"


#: One rule for a path inside the repo, for reads and for writes.
contained = params_core.contained


def _contain(root: Path, row: FileRow) -> FileRow:
    if contained(root, row.path):
        return row
    return FileRow(row.path, SKIP, OUTSIDE, True)


def write_kit(plan: KitPlan) -> KitPlan:
    """Write each file of the plan that has an action. Each file goes to a
    new temporary file next to it (`O_CREAT | O_EXCL`: created, never
    followed), then into place in one step; a planned new file never
    replaces a file that came there after the plan. The path is checked
    again right before. A file that is there keeps its mode; a new one is made with
    `0o666` and the OS takes the umask off, as for any other new file. A
    failure names the files written before it."""
    done: list[str] = []
    for row in plan.files:
        if row.action not in WRITES or row.content is None:
            continue
        if not contained(plan.root, row.path):
            raise KitError(f"{row.path}: {OUTSIDE}")
        target = plan.root / row.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not contained(plan.root, row.path):
            raise KitError(f"{row.path}: {OUTSIDE}")
        temporary: Path | None = None
        try:
            mode = _mode_of(target)
            handle, temporary = _new_temporary(target)
            with os.fdopen(handle, "wb") as stream:
                stream.write(row.content)
            if mode is not None:
                os.chmod(temporary, mode)
            if row.action == CREATE:
                _place_new(temporary, target)
            else:
                os.replace(temporary, target)
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            kind = type(exc).__name__
            before = ", ".join(done) if done else "none"
            raise KitError(
                f"{row.path} could not be written ({kind}); written before it: {before}"
            ) from None
        done.append(row.path)
    return plan


#: The flags of a new temporary file: created here or refused (`O_EXCL`, so
#: a link at the name is never followed), and the bytes as they are
#: (`O_BINARY`, Windows).
_NEW_FILE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
#: How many random names a new temporary file tries.
_TEMPORARY_TRIES = 100


def _new_temporary(target: Path) -> tuple[int, Path]:
    """A new temporary file next to `target`, open for writing. Made with
    mode `0o666`, so the OS takes the umask off: the umask is never read
    (reading it is a set and a set back, which no other thread may see)."""
    for _ in range(_TEMPORARY_TRIES):
        name = target.parent / f".{target.name}.{secrets.token_hex(6)}.fs-tmp"
        try:
            return os.open(name, _NEW_FILE_FLAGS, 0o666), name
        except FileExistsError:
            continue
    raise FileExistsError(f"no free temporary name next to {target.name}")


def _place_new(temporary: Path, target: Path) -> None:
    """Put a planned new file into place, never onto a file (or link) that
    came there after the plan: the target name is taken first with
    `O_CREAT | O_EXCL`, which fails if anything is there, then the new file
    replaces that empty one. On a failure the empty one goes again."""
    handle = os.open(target, _NEW_FILE_FLAGS, 0o666)
    try:
        taken = os.fstat(handle)
    finally:
        os.close(handle)
    try:
        os.replace(temporary, target)
    except OSError:
        try:
            if os.path.samestat(os.lstat(target), taken):
                target.unlink()
        except OSError:
            pass
        raise


def _mode_of(target: Path) -> int | None:
    """The mode of the file that is there, or `None` for a new file."""
    try:
        return stat.S_IMODE(target.stat().st_mode)
    except OSError:
        return None
