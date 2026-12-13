"""Parameter profiles (#81): the env swaps of a deploy, on a staged copy.

Pure core. No tenant call happens here. The one write is the staged copy, in a
directory the caller gives. **The repo is never touched**: the swaps run on the
copy, and a test holds the bytes of every repo file before and after.

**The file.** `parameter.yml` at the repo root, or `.deploy/parameter.yml`
(both at once is refused), in the `find_replace` shape of fabric-cicd, so a
client file that exists today works as it is (#113 §2):

```yaml
find_replace:
  - find_value: "<the dev literal the repo holds>"
    replace_value:
      prod: "<the prod value>"
    item_type: Notebook                     # optional, a string or a list
    item_name: ["Load Sales"]               # optional, a string or a list
    file_path: "Load Sales.Notebook/*.py"   # optional, repo-relative, glob
    is_regex: "true"                        # optional
```

**Not verified against fabric-cicd.** The shape is built from the format as
this module knows it; its docs were not read. These semantics are fs's own
choice, and a client file that relies on different ones can swap differently:

- The env keys of `replace_value` match the env name with case folded
  (`PROD` is `prod`). Two keys that differ only in case are refused.
  `_ALL_` is a value for every env.
- `is_regex` is a YAML boolean or the string `"true"` / `"false"`. With a
  regex, the first capture group is the part that is replaced; a pattern with
  no group replaces the whole match.
- `file_path` is a glob relative to the repo root. A leading `/` or `./` is
  dropped. `*` and `?` stay inside one folder, `**` crosses folders.
- `item_type` and `item_name` match the `.platform` metadata of the item
  folder, or its folder name when there is no `.platform`.
- Dynamic values: `$workspace.$id` (or `$workspace.id`) is the id of the
  deploy env's workspace (`Profile.deploy_target`). `$items...` and
  `$sqlendpointid` are resolved by `fs deploy --plan` (#79); until then a
  stage refuses them.

**The safe defaults.** A swap that is not applied deploys a dev value to
prod, which is the outage this file exists to stop. So a stage refuses:

- a top-level key other than `find_replace` (`key_value_replace`,
  `spark_pool`, `semantic_model_binding`), rather than ignore it;
- an unknown key inside an entry: a mistyped filter would widen the swap;
- a target env other than the repo's own that some entry names no value for.
  An entry that must keep the dev value says so: its value is the find value;
- a symlink anywhere in an item folder, a symlinked item folder, and a
  symlinked `parameter.yml`;
- a regex with a nested quantifier (`(a+)+`), and a text file over 8 MB that
  an entry swaps in. The regex check is a heuristic against catastrophic
  backtracking, not a proof that a pattern is cheap.

**`.platform` is never changed.** It holds the logical id of the item, and
the deploy binds by it (notebooks and pipelines keep their logical id swap
for the deploy, #113 §1).

**The repo guard is a convenience, not a security boundary.** It finds a
value of another env written out in an item folder: as it is, in any case,
in UTF-8 or UTF-16 with a byte order mark, and behind JSON `\\uXXXX`
escapes. It does not find a value built by a join (`"prod-" & "server"`), an
encoding it does not read, or a file over 8 MB past its first 8 MB.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from fabricsensei.core.deploy.local import is_sent_path

if TYPE_CHECKING:
    from fabricsensei.core.profiles import Profile

#: The file, at the repo root or in `.deploy/`.
PARAMETER_FILE = "parameter.yml"
PARAMETER_PATHS = (PARAMETER_FILE, f".deploy/{PARAMETER_FILE}")
#: The env the repo holds. The repo stays dev-literal (#113 §2).
DEV_ENV = "dev"
#: A `replace_value` key that holds the value for every env.
ALL_ENVS = "_all_"
#: The one top-level key fs applies.
FIND_REPLACE = "find_replace"

#: Size limits: the parameter file, and each text file a stage swaps or the
#: guard reads.
MAX_PARAMETER_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 8 * 1024 * 1024

#: The dynamic values. The workspace id is resolved here; the others by the
#: plan of #79.
WORKSPACE_ID = frozenset({"$workspace.$id", "$workspace.id"})
PLAN_RESOLVED = ("$items.", "$sqlendpointid")
NOT_YET = "is resolved by fs deploy --plan (#79)"

_ENTRY_KEYS = frozenset(
    {"find_value", "replace_value", "item_type", "item_name", "file_path", "is_regex"}
)

#: The item metadata file. Its logical id is never swapped.
PLATFORM_FILE = ".platform"

#: Folder suffix → item type, for a folder with no `.platform`.
FOLDER_TYPES: dict[str, str] = {
    ".Report": "Report",
    ".SemanticModel": "SemanticModel",
    ".Dataset": "SemanticModel",
    ".Notebook": "Notebook",
    ".DataPipeline": "DataPipeline",
}

#: Directories that never hold an item, and are never scanned.
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__"})
#: How deep below the root an item folder is looked for.
MAX_DEPTH = 4


class ParamsError(ValueError):
    """`parameter.yml` cannot be applied, or a stage cannot be made.

    The message names the entry by its number and the field by its name. It
    never quotes a literal value: a replace value is a prod id or a
    connection string.
    """


@functools.lru_cache(maxsize=256)
def _glob(pattern: str) -> re.Pattern[str]:
    """A `file_path` glob: `*` and `?` stay in one folder, `**` crosses."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def is_dynamic(value: str) -> bool:
    """Whether a replace value is resolved at deploy, not written as it is."""
    return value.startswith("$")


@dataclass(frozen=True)
class Replace:
    """One `find_replace` entry. `number` counts from 1, as a person reads."""

    number: int
    find: str
    values: dict[str, str]
    item_types: tuple[str, ...] = ()
    item_names: tuple[str, ...] = ()
    file_paths: tuple[str, ...] = ()
    is_regex: bool = False

    def value_for(self, env: str) -> str | None:
        """The replace value for `env`, or `None` when the entry names none."""
        key = env.casefold()
        if key in self.values:
            return self.values[key]
        return self.values.get(ALL_ENVS)

    def applies_to(self, item: Item, relative: str) -> bool:
        """Whether this entry's filters take this file of this item."""
        if self.item_types and item.type.casefold() not in {
            kind.casefold() for kind in self.item_types
        }:
            return False
        if self.item_names and item.name not in self.item_names:
            return False
        if self.file_paths and not any(
            _glob(pattern).match(relative) for pattern in self.file_paths
        ):
            return False
        return True

    def apply(self, text: str, value: str) -> tuple[str, int]:
        """`text` with the swap made, and how many times it was made."""
        if not self.is_regex:
            return text.replace(self.find, value), text.count(self.find)
        pattern = re.compile(self.find)

        def swap(match: re.Match[str]) -> str:
            if not pattern.groups:
                return value
            whole, start = match.group(0), match.start()
            head, tail = match.start(1) - start, match.end(1) - start
            return whole[:head] + value + whole[tail:]

        return pattern.subn(swap, text)


@dataclass(frozen=True)
class Params:
    """A parsed parameter file. No entry is a file with nothing to swap.

    `other_keys` are the top-level keys fs does not apply. The guard reads
    past them; a stage refuses them.
    """

    entries: tuple[Replace, ...] = ()
    other_keys: tuple[str, ...] = ()

    @property
    def envs(self) -> tuple[str, ...]:
        """Every env some entry names, `_all_` left out, sorted."""
        return tuple(
            sorted({env for entry in self.entries for env in entry.values} - {ALL_ENVS})
        )


@dataclass(frozen=True)
class Item:
    """One deployable item folder, relative to the repo root."""

    name: str
    type: str
    folder: str


@dataclass(frozen=True)
class Swap:
    """Swaps made in one staged file, by one entry."""

    file: str
    entry: int
    count: int


@dataclass(frozen=True)
class Staged:
    """A staged copy: where it is, the items in it, and every swap made.

    `unused` holds the entries that swapped nothing for this env. The plan
    shows them: a find value the repo no longer holds is a swap that silently
    stopped working.
    """

    dir: Path
    items: tuple[Item, ...]
    swaps: tuple[Swap, ...] = ()
    unused: tuple[int, ...] = ()


@dataclass(frozen=True)
class Leak:
    """A value of another env, found in an item file."""

    file: str
    line: int
    env: str
    entry: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "env": self.env,
            "entry": self.entry,
        }

    @property
    def text(self) -> str:
        """The finding as one line. The value itself is never quoted."""
        return (
            f"{self.file}:{self.line}: holds the {self.env} value of "
            f"{PARAMETER_FILE} entry {self.entry}"
        )


# -- parse ---------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """A safe loader with no anchor and no alias: a small file stays small."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise ParamsError(f"{PARAMETER_FILE} uses a YAML anchor or alias")
        return super().compose_node(parent, index)


def _strings(value: Any, number: int, key: str) -> tuple[str, ...]:
    """A filter: absent, a string, or a list of strings."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise ParamsError(f"entry {number}: {key} must be a string or a list of strings")


def _flag(value: Any, number: int) -> bool:
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ParamsError(f"entry {number}: is_regex must be true or false")


def _file_pattern(pattern: str) -> str:
    """A `file_path` filter as a repo-relative POSIX glob."""
    text = pattern.replace("\\", "/").strip()
    while text.startswith(("./", "/")):
        text = text.removeprefix(".").removeprefix("/")
    return text


def _values(value: Any, number: int) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ParamsError(f"entry {number}: replace_value must map an env to a value")
    values: dict[str, str] = {}
    for env, item in value.items():
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            raise ParamsError(
                f"entry {number}: the {str(env)!r} value of replace_value is not a "
                "string"
            )
        key = str(env).casefold()
        if key in values:
            raise ParamsError(
                f"entry {number}: two env keys of replace_value differ only in case "
                f"({key!r})"
            )
        values[key] = str(item)
    return values


def too_costly(pattern: str) -> bool:
    """Whether a regex has a nested quantifier: a group that holds `+`, `*`
    or `{n,}` and is itself quantified. A heuristic, not a proof."""
    stack: list[bool] = []
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            stack.append(False)
        elif char == ")":
            inner = stack.pop() if stack else False
            following = pattern[index + 1 : index + 2]
            quantified = following in ("+", "*", "{")
            if inner and quantified:
                return True
            if stack and (inner or quantified):
                stack[-1] = True
        elif (char in "+*" or re.match(r"\{\d*,\}", pattern[index:])) and stack:
            stack[-1] = True
        index += 1
    return False


def _entry(raw: Any, number: int) -> Replace:
    if not isinstance(raw, dict):
        raise ParamsError(f"entry {number} of {FIND_REPLACE} is not a mapping")
    unknown = sorted(str(key) for key in raw if key not in _ENTRY_KEYS)
    if unknown:
        raise ParamsError(
            f"entry {number}: unknown key {unknown[0]!r} — fs knows "
            + ", ".join(sorted(_ENTRY_KEYS))
        )
    find = raw.get("find_value")
    if isinstance(find, (int, float)) and not isinstance(find, bool):
        find = str(find)
    if not isinstance(find, str) or not find:
        raise ParamsError(f"entry {number}: find_value must be a non-empty string")
    is_regex = _flag(raw.get("is_regex"), number)
    if is_regex:
        try:
            re.compile(find)
        except re.error:
            raise ParamsError(
                f"entry {number}: find_value is not a valid regex"
            ) from None
        if too_costly(find):
            raise ParamsError(
                f"entry {number}: find_value regex too costly (a nested "
                "quantifier) — rewrite it without one."
            )
    paths = _strings(raw.get("file_path"), number, "file_path")
    return Replace(
        number=number,
        find=find,
        values=_values(raw.get("replace_value"), number),
        item_types=_strings(raw.get("item_type"), number, "item_type"),
        item_names=_strings(raw.get("item_name"), number, "item_name"),
        file_paths=tuple(_file_pattern(path) for path in paths),
        is_regex=is_regex,
    )


def parse_params(text: str) -> Params:
    """Parameter file text as `Params`, or a `ParamsError`."""
    if len(text.encode("utf-8")) > MAX_PARAMETER_BYTES:
        raise ParamsError(f"{PARAMETER_FILE} is larger than 1 MB")
    try:
        raw = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError:
        raise ParamsError(f"{PARAMETER_FILE} is not valid YAML") from None
    if raw is None:
        return Params()
    if not isinstance(raw, dict):
        raise ParamsError(f"{PARAMETER_FILE} is not a mapping")
    entries = raw.get(FIND_REPLACE)
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ParamsError(f"{FIND_REPLACE} must be a list")
    return Params(
        entries=tuple(_entry(entry, n) for n, entry in enumerate(entries, start=1)),
        other_keys=tuple(sorted(str(key) for key in raw if key != FIND_REPLACE)),
    )


def contained(root: Path, relative: str) -> bool:
    """Whether `root/relative` stays inside `root`: no part of the path below
    `root` is a symlink (the file, a parent folder, a nested one), and the
    resolved path is under the resolved root."""
    base = root.resolve()
    current = base
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return False
    try:
        (base / relative).resolve().relative_to(base)
    except (ValueError, OSError):
        return False
    return True


def parameter_path(repo_dir: Path | str) -> Path | None:
    """The repo's parameter file, or `None`. Two files, or a link, is refused."""
    root = Path(repo_dir)
    found = [
        root / name
        for name in PARAMETER_PATHS
        if (root / name).is_symlink() or (root / name).exists()
    ]
    if len(found) > 1:
        raise ParamsError(
            f"the repo holds both {PARAMETER_PATHS[0]} and {PARAMETER_PATHS[1]} — "
            "keep one."
        )
    if not found:
        return None
    relative = found[0].relative_to(root).as_posix()
    # A link anywhere on the way (a `.deploy/` folder that is a link too)
    # would read a file outside the repo.
    if not contained(root, relative) or not found[0].is_file():
        raise ParamsError(f"{relative} is a symlink or not a file")
    return found[0]


def load_params(repo_dir: Path | str) -> Params:
    """The repo's parameter file, or no entry when the repo has none."""
    path = parameter_path(repo_dir)
    if path is None:
        return Params()
    try:
        if path.stat().st_size > MAX_PARAMETER_BYTES:
            raise ParamsError(f"{PARAMETER_FILE} is larger than 1 MB")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ParamsError(f"{PARAMETER_FILE} could not be read") from None
    return parse_params(text)


# -- items ---------------------------------------------------------------


def _platform(folder: Path) -> tuple[str, str] | None:
    """`(displayName, type)` from a `.platform`, or `None`."""
    path = folder / PLATFORM_FILE
    if not path.is_file() or path.is_symlink():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    metadata = document.get("metadata") if isinstance(document, dict) else None
    if not isinstance(metadata, dict):
        return None
    name, kind = metadata.get("displayName"), metadata.get("type")
    if isinstance(name, str) and isinstance(kind, str) and name and kind:
        return name, kind
    return None


def _is_item_folder(folder: Path) -> bool:
    return folder.suffix in FOLDER_TYPES or (folder / PLATFORM_FILE).exists()


def _item(folder: Path, root: Path) -> Item | None:
    found = _platform(folder)
    relative = folder.relative_to(root).as_posix()
    if found is not None:
        return Item(name=found[0], type=found[1], folder=relative)
    kind = FOLDER_TYPES.get(folder.suffix)
    if kind is None:
        return None
    return Item(name=folder.stem, type=kind, folder=relative)


def _walk_items(folder: Path, root: Path, depth: int) -> Iterator[Item]:
    for entry in sorted(folder.iterdir()):
        if entry.is_symlink():
            if entry.is_dir() and _is_item_folder(entry):
                raise ParamsError(
                    f"{entry.relative_to(root).as_posix()} is a symlinked item "
                    "folder — a deploy reads real folders only."
                )
            continue
        if not entry.is_dir():
            continue
        item = _item(entry, root)
        if item is not None:
            yield item
            continue
        if entry.name in SKIP_DIRS or entry.name.startswith("."):
            continue
        if depth < MAX_DEPTH:
            yield from _walk_items(entry, root, depth + 1)


def deployable_items(repo_dir: Path | str) -> tuple[Item, ...]:
    """Every item folder of the repo: a folder with a `.platform`, or one
    named `<name>.<Type>` for a type fs deploys. A symlinked one is refused."""
    root = Path(repo_dir)
    if not root.is_dir():
        raise ParamsError(f"{root} is not a directory")
    return tuple(_walk_items(root, root, 0))


def _files(folder: Path) -> Iterator[Path]:
    for path in sorted(folder.rglob("*")):
        if path.is_file() or path.is_symlink():
            yield path


def _entries(folder: Path) -> Iterator[Path]:
    """Every entry under `folder`: files, folders, links and special files.
    A link to a folder is yielded and not walked."""
    for current, folders, files in os.walk(folder, followlinks=False):
        base = Path(current)
        for name in sorted(folders + files):
            yield base / name


#: The largest file a stage copies: the size rule of the deploy (`local`).
STAGE_MAX_FILE = 20 * 1024 * 1024


def _not_copyable(path: Path) -> str:
    """Why `path` is not copied into a stage, or `""`. Read with `lstat`, so
    a link is seen as a link: a symlink, a hard-linked file (another path
    can change it), a special file (a FIFO would block the copy), or a file
    over the size rule."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return "is a symlink"
    if stat.S_ISDIR(info.st_mode):
        return ""
    if not stat.S_ISREG(info.st_mode):
        return "is not a regular file"
    if info.st_nlink > 1:
        return f"has {info.st_nlink} hard links"
    if info.st_size > STAGE_MAX_FILE:
        return f"is over {STAGE_MAX_FILE // 2**20} MB"
    return ""


def _is_sent(path: Path, item_root: Path) -> bool:
    """Whether the deploy sends `path`, an entry of the item folder
    `item_root` (`local.is_sent_path`). A real folder is judged as the folder
    of a file. `.pbi/` and `cache.abf` are never sent, so a stage neither
    checks nor copies them: a large Desktop model cache stages."""
    rel = path.relative_to(item_root).as_posix()
    if path.is_dir() and not path.is_symlink():
        return is_sent_path(f"{rel}/x")
    return is_sent_path(rel)


def _unsent(item_root: Path) -> Any:
    """A `copytree` ignore that drops each entry the deploy never sends."""

    def ignore(current: str, names: list[str]) -> set[str]:
        base = Path(current)
        return {name for name in names if not _is_sent(base / name, item_root)}

    return ignore


def _copy_checked(source: str, destination: str) -> str:
    """`shutil.copy2`, after the same check again: a file swapped for a link
    or a FIFO after the first look is refused, not copied."""
    refusal = _not_copyable(Path(source))
    if refusal:
        raise OSError(f"not copied: {refusal}")
    return shutil.copy2(source, destination)


# -- stage ---------------------------------------------------------------


def _inside(tmp: Path, root: Path) -> bool:
    """Whether `tmp` is `root` or below it, by file identity, so a path that
    differs only in case on a case-insensitive volume is still caught."""
    probe = Path(os.path.abspath(tmp))
    for candidate in (probe, *probe.parents):
        try:
            if candidate.exists() and os.path.samefile(candidate, root):
                return True
        except OSError:
            continue
    return False


def _check_env(params: Params, env: str, repo_env: str) -> None:
    """A target env other than the repo's own: every entry names a value."""
    if env.casefold() == repo_env.casefold():
        return
    for entry in params.entries:
        if entry.value_for(env) is None:
            named = ", ".join(sorted(set(entry.values) - {ALL_ENVS})) or "none"
            raise ParamsError(
                f"entry {entry.number} of {PARAMETER_FILE} names no value for env "
                f"{env!r} (it names: {named}) — the dev value would deploy as it is."
                f" Fill in the {env} value in {PARAMETER_FILE}."
            )


def _resolve(
    params: Params, env: str, profile: Profile | None
) -> dict[int, str]:
    """Each entry's value for `env`, with the workspace id filled in."""
    resolved: dict[int, str] = {}
    for entry in params.entries:
        value = entry.value_for(env)
        if value is None:
            continue
        if value.casefold() in WORKSPACE_ID:
            if profile is None:
                raise ParamsError(
                    f"entry {entry.number}: {value} needs the client's deploy env "
                    f"{env!r}"
                )
            from fabricsensei.core.profiles import ProfileError

            try:
                value = profile.deploy_target(env)[1]
            except ProfileError as exc:
                raise ParamsError(f"entry {entry.number}: {exc}") from None
        elif value.casefold().startswith(PLAN_RESOLVED):
            raise ParamsError(f"entry {entry.number}: {value} {NOT_YET}")
        elif is_dynamic(value):
            raise ParamsError(
                f"entry {entry.number}: an unknown dynamic value — fs resolves "
                "$workspace.$id, $items and $sqlendpointid only."
            )
        resolved[entry.number] = value
    return resolved


def stage_repo(
    repo_dir: Path | str,
    env: str,
    *,
    tmp: Path | str,
    params: Params | None = None,
    repo_env: str = DEV_ENV,
    profile: Profile | None = None,
) -> Staged:
    """Copy the deployable item folders of `repo_dir` to `tmp/stage` and make
    the swaps of `env` there. The repo is read, never written.

    `profile` resolves `$workspace.$id` through its deploy env.
    """
    root = Path(repo_dir).resolve()
    if _inside(Path(tmp), root):
        raise ParamsError("the stage directory is inside the repo — pass another tmp")
    params = load_params(root) if params is None else params
    if params.other_keys:
        raise ParamsError(
            f"{PARAMETER_FILE} uses {params.other_keys[0]!r}, which fs does not "
            f"apply — only {FIND_REPLACE} is applied, so nothing is staged."
        )
    _check_env(params, env, repo_env)
    resolved = _resolve(params, env, profile)
    items = deployable_items(root)
    target = Path(tmp).resolve() / "stage"
    if target.exists():
        raise ParamsError(f"{target} exists — pass an empty tmp")
    for item in items:
        for path in _entries(root / item.folder):
            if not _is_sent(path, root / item.folder):
                continue
            refusal = _not_copyable(path)
            if refusal:
                raise ParamsError(
                    f"{path.relative_to(root).as_posix()} {refusal} — "
                    "a stage copies real files only."
                )
    target.mkdir(parents=True)
    swaps: list[Swap] = []
    for item in items:
        destination = target / item.folder
        try:
            shutil.copytree(
                root / item.folder,
                destination,
                ignore=_unsent(root / item.folder),
                copy_function=_copy_checked,
            )
        except (shutil.Error, OSError) as exc:
            # A file that changed between the check and the copy: the class
            # only, never a path list from the error.
            raise ParamsError(
                f"{item.folder} could not be staged ({type(exc).__name__})"
            ) from None
        for path in _files(destination):
            if path.name == PLATFORM_FILE:
                continue
            relative = path.relative_to(target).as_posix()
            swaps.extend(_swap_file(path, item, relative, params.entries, resolved))
    used = {swap.entry for swap in swaps}
    unused = tuple(number for number in resolved if number not in used)
    return Staged(dir=target, items=items, swaps=tuple(swaps), unused=unused)


def _swap_file(
    path: Path,
    item: Item,
    relative: str,
    entries: tuple[Replace, ...],
    resolved: dict[int, str],
) -> list[Swap]:
    """Make the swaps of every entry that takes this file. A file that is not
    UTF-8 text is copied as it is. A file over 8 MB is refused."""
    wanted = [e for e in entries if e.number in resolved
              and e.applies_to(item, relative)]  # fmt: skip
    if not wanted:
        return []
    if path.stat().st_size > MAX_TEXT_BYTES:
        raise ParamsError(f"{relative} is larger than 8 MB — fs swaps up to 8 MB.")
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return []
    made: list[Swap] = []
    for entry in wanted:
        text, count = entry.apply(text, resolved[entry.number])
        if count:
            made.append(Swap(file=relative, entry=entry.number, count=count))
    if made:
        # Bytes, not text mode: a CRLF file stays CRLF.
        path.write_bytes(text.encode("utf-8"))
    return made


def stage(
    repo_dir: Path | str,
    env: str,
    *,
    tmp: Path | str,
    profile: Profile | None = None,
) -> Path:
    """The staged copy of `repo_dir` for `env`, with its swaps made.

    The seam #79 and #80 call. `stage_repo` returns the same copy with the
    items and the swaps, for a plan that shows them.
    """
    return stage_repo(repo_dir, env, tmp=tmp, profile=profile).dir


# -- the repo guard --------------------------------------------------------

_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _read_text(path: Path) -> str | None:
    """Up to 8 MB of a file as text, or `None` for a binary file."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_TEXT_BYTES)
    except OSError:
        return None
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8-sig", errors="replace")


def _literal(value: str) -> re.Pattern[str]:
    """`value` as a whole token, in any case: not inside a longer word."""
    return re.compile(rf"(?<![\w-]){re.escape(value)}(?![\w-])", re.IGNORECASE)


def check_repo_dev_literal(repo_dir: Path | str, params: Params) -> list[Leak]:
    """Every line of an item file that holds a value of another env.

    The repo stays dev-literal (#113 §2): a prod value committed back is the
    swap undone, and the next dev deploy sends prod ids. A value that is the
    same as the entry's find value, or as its dev value, is no leak. A dynamic
    value is not scanned.
    """
    root = Path(repo_dir).resolve()
    own = DEV_ENV
    wanted: list[tuple[re.Pattern[str], str, int]] = []
    for entry in params.entries:
        for name, value in entry.values.items():
            if name in (own, ALL_ENVS) or not value or is_dynamic(value):
                continue
            if value in (entry.find, entry.values.get(own)):
                continue
            wanted.append((_literal(value), name, entry.number))
    items = deployable_items(root)
    if not wanted:
        return []
    leaks: set[Leak] = set()
    for item in items:
        for path in _files(root / item.folder):
            if path.is_symlink():
                continue
            text = _read_text(path)
            if text is None:
                continue
            relative = path.relative_to(root).as_posix()
            for number, line in enumerate(text.splitlines(), start=1):
                unescaped = _JSON_ESCAPE.sub(lambda m: chr(int(m[1], 16)), line)
                for pattern, name, entry in wanted:
                    if pattern.search(line) or pattern.search(unescaped):
                        leaks.add(Leak(relative, number, name, entry))
    return sorted(leaks, key=lambda leak: (leak.file, leak.line, leak.entry, leak.env))


@dataclass(frozen=True)
class ParamsCheck:
    """`fs deploy --check-params`: the file, its envs and every leak."""

    found: bool
    params: Params = field(default_factory=Params)
    leaks: tuple[Leak, ...] = ()


def check_params(repo_dir: Path | str) -> ParamsCheck:
    """Read the parameter file and run the repo guard on its repo."""
    root = Path(repo_dir)
    found = parameter_path(root) is not None
    params = load_params(root)
    leaks = tuple(check_repo_dev_literal(root, params))
    return ParamsCheck(found=found, params=params, leaks=leaks)
