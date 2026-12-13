"""The item folders of a repo, and their definition parts.

An item folder ends in `.SemanticModel` (or the old `.Dataset`), `.Report`,
`.Notebook` or `.DataPipeline`, and holds a `.platform`. The `.platform`
names the item: its `metadata.type` and `metadata.displayName` are what a
deploy matches in the workspace, and its `config.logicalId` is the second
key. The folder name is never the name (`core/pbip.py` says why).

A part is one file of the folder: its path inside the folder (`/`, never
`\\`) and its bytes. The request sends the bytes base64 (`InlineBase64`, as
the Fabric item definition APIs take them). Left out (`is_sent_path`): the
`.pbi/` folder (the local settings and the model cache of PBI Desktop), the
files of the old Git format, and every other dot file. The `.platform` itself
is a part: the create and the update (`updateMetadata=True`) read the name
from it.

Links and files:

- A symlink is followed only when its target is inside the repo. A link that
  leaves the repo, or points nowhere, is a preflight failure, and no file of
  that folder is read (`scan`).
- Each file is opened with `O_NOFOLLOW` (on its real path, checked inside the
  repo), and the open descriptor is checked with `fstat`: a file that is not
  a regular file, or that has more than one hard link, is refused, and the
  bytes come from that descriptor only. A link swapped in after the check
  fails the open. Where `O_NOFOLLOW` is missing (Windows), the real path is
  checked for a link before the open, and after it the descriptor must still
  be the file at that path (same file, no link): a swap fails that check.
- A file over `MAX_FILE_BYTES`, or a definition over `MAX_ITEM_BYTES`, is a
  `size` failure. A file or a folder that cannot be read is a `read`
  failure: nothing is left out in silence.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fabricsensei.core.inventory import normalize_name
from fabricsensei.core.pbip import MAX_DEPTH, PLATFORM_FILE, SKIP_DIRS

#: The Fabric item types `fs deploy` sends.
TYPE_MODEL = "SemanticModel"
TYPE_REPORT = "Report"
TYPE_NOTEBOOK = "Notebook"
TYPE_PIPELINE = "DataPipeline"

#: Folder suffix → item type.
FOLDER_TYPES: dict[str, str] = {
    ".SemanticModel": TYPE_MODEL,
    ".Dataset": TYPE_MODEL,
    ".Report": TYPE_REPORT,
    ".Notebook": TYPE_NOTEBOOK,
    ".DataPipeline": TYPE_PIPELINE,
}

#: The plain word of each type, as the plan prints it (the words of #140).
TYPE_WORDS: dict[str, str] = {
    TYPE_MODEL: "model",
    TYPE_REPORT: "report",
    TYPE_NOTEBOOK: "notebook",
    TYPE_PIPELINE: "pipeline",
}

#: Folders inside an item folder that are never sent: the local settings and
#: the model cache of PBI Desktop.
EXCLUDED_DIRS = frozenset({".pbi"})
#: Files that are never sent: the cache, the files of the old Git format,
#: and the litter of a file manager.
EXCLUDED_FILES = frozenset(
    {"cache.abf", "item.config.json", "item.metadata.json", ".DS_Store"}
)

#: The largest file, and the largest definition, `fs` sends.
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_ITEM_BYTES = 100 * 1024 * 1024

#: The failures of a read, as preflight rule names.
READ_FAILED = "read"
FILE_REFUSED = "file"
TOO_LARGE = "size"

#: A logical id of all zeros names no item.
ZERO_ID = "00000000-0000-0000-0000-000000000000"


def fold(name: str) -> str:
    """A name as a duplicate check compares it: NFKC, no format characters
    (zero-width and the like, category Cf), one space for each run of
    spaces, and no case."""
    text = unicodedata.normalize("NFKC", name)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return " ".join(text.split()).casefold()


def is_sent_path(rel: str) -> bool:
    """Whether a path inside an item folder is a part: no excluded or dot
    folder on the way, and not an excluded or dot file (`.platform` is
    sent)."""
    *folders, name = rel.split("/")
    for folder in folders:
        if folder in EXCLUDED_DIRS or folder in SKIP_DIRS or folder.startswith("."):
            return False
    if name in EXCLUDED_FILES:
        return False
    return not name.startswith(".") or name == PLATFORM_FILE


@dataclass(frozen=True)
class Part:
    """One file of a definition: its path in the folder, and its bytes."""

    path: str
    payload: bytes

    def body(self) -> dict[str, str]:
        """The part as the item definition APIs take it."""
        return {
            "path": self.path,
            "payload": base64.b64encode(self.payload).decode("ascii"),
            "payloadType": "InlineBase64",
        }


@dataclass(frozen=True)
class LocalItem:
    """One item folder. `name` and `type` come from `.platform`; `problem`
    says why they could not, and is empty when they did."""

    folder: Path
    rel: str
    type: str
    name: str = ""
    logical_id: str = ""
    description: str = ""
    problem: str = ""

    @property
    def word(self) -> str:
        return TYPE_WORDS.get(self.type, self.type)

    @property
    def label(self) -> str:
        """`model Sales`: how the plan names the item."""
        return f"{self.word} {self.name or self.folder.name}"

    @property
    def key(self) -> tuple[str, str]:
        return (self.type, self.name)


@dataclass
class Scan:
    """The files of one item folder, the links that leave the repo, and the
    folders that could not be listed."""

    files: list[tuple[str, Path]] = field(default_factory=list)
    escapes: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)


@dataclass
class Read:
    """The parts of one folder, and each failure as `(rule, message)`."""

    parts: tuple[Part, ...] = ()
    failures: list[tuple[str, str]] = field(default_factory=list)


def _platform(folder: Path) -> tuple[dict[str, Any], str]:
    """The `.platform` as a mapping, or `({}, why)`. The file's text is never
    quoted back: it is a project file."""
    path = folder / PLATFORM_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, f"{PLATFORM_FILE} is missing"
    except (OSError, UnicodeDecodeError, ValueError):
        return {}, f"{PLATFORM_FILE} could not be read"
    if not isinstance(document, dict) or not isinstance(document.get("metadata"), dict):
        return {}, f"{PLATFORM_FILE} has no metadata block"
    return document, ""


def read_item(folder: Path, root: Path) -> LocalItem:
    """One item folder as a `LocalItem`."""
    rel = folder.relative_to(root).as_posix()
    fallback = FOLDER_TYPES[folder.suffix]
    document, problem = _platform(folder)
    if problem:
        return LocalItem(folder=folder, rel=rel, type=fallback, problem=problem)
    metadata = document["metadata"]
    config = document.get("config") if isinstance(document.get("config"), dict) else {}
    name = normalize_name(metadata.get("displayName"))
    item_type = normalize_name(metadata.get("type"))
    logical = normalize_name(config.get("logicalId")).lower()
    if not name or not item_type:
        return LocalItem(
            folder=folder,
            rel=rel,
            type=fallback,
            name=name,
            problem=f"{PLATFORM_FILE} names no displayName and type",
        )
    if item_type not in TYPE_WORDS:
        return LocalItem(
            folder=folder,
            rel=rel,
            type=item_type,
            name=name,
            problem=f"{PLATFORM_FILE} says type {item_type}, which fs does not deploy",
        )
    return LocalItem(
        folder=folder,
        rel=rel,
        type=item_type,
        name=name,
        logical_id="" if logical == ZERO_ID else logical,
        description=normalize_name(metadata.get("description")),
    )


def _walk(root: Path, base: Path, depth: int, found: list[Path]) -> None:
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_dir():
            continue
        if entry.suffix in FOLDER_TYPES:
            found.append(entry)
            continue
        if entry.is_symlink() or entry.name in SKIP_DIRS or entry.name.startswith("."):
            continue
        if depth < MAX_DEPTH:
            _walk(root, entry, depth + 1, found)


def enumerate_items(root: Path) -> tuple[LocalItem, ...]:
    """Every item folder under `root`, `MAX_DEPTH` down at most. An item
    folder that is a link is listed too: `scan` checks where it goes."""
    found: list[Path] = []
    _walk(root, root, 0, found)
    return tuple(read_item(folder, root) for folder in found)


def inside(path: str, root: str) -> bool:
    """`path` is `root` or lies under it. Both are real paths."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def scan(folder: Path, root: Path) -> Scan:
    """The files to send from one item folder, and each link that leaves the
    repo (or points nowhere). A link inside the repo is followed, once."""
    real_root = os.path.realpath(root)
    found = Scan()

    def check(path: Path, rel: str) -> bool:
        if not path.is_symlink():
            return True
        target = os.path.realpath(path)
        if os.path.exists(target) and inside(target, real_root):
            return True
        found.escapes.append(rel)
        return False

    if not check(folder, "."):
        return found
    seen: set[str] = set()
    for rel, path in _files(folder, folder, seen, check, found.unread):
        found.files.append((rel, path))
    found.files.sort()
    return found


def _files(
    base: Path, here: Path, seen: set[str], check: Any, unread: list[str]
) -> Iterator[tuple[str, Path]]:
    real = os.path.realpath(here)
    if real in seen:
        return
    seen.add(real)
    try:
        entries = sorted(here.iterdir())
    except OSError:
        unread.append(here.relative_to(base).as_posix() if here != base else ".")
        return
    for entry in entries:
        rel = entry.relative_to(base).as_posix()
        if not check(entry, rel):
            continue
        if entry.is_dir():
            if is_sent_path(f"{rel}/x"):
                yield from _files(base, entry, seen, check, unread)
        elif is_sent_path(rel):
            yield rel, entry


def _is_link(real: str) -> bool:
    """Whether `real` is a link now (or cannot be read): the check before the
    open where `O_NOFOLLOW` is missing (Windows)."""
    try:
        return stat.S_ISLNK(os.lstat(real).st_mode)
    except OSError:
        return True


def _same_file(real: str, info: os.stat_result) -> bool:
    """Whether the open descriptor (`info`) is still the file at `real`, and
    `real` is no link: the check after the open where `O_NOFOLLOW` is
    missing. A link swapped in between the check and the open fails here."""
    try:
        now = os.lstat(real)
    except OSError:
        return False
    return not stat.S_ISLNK(now.st_mode) and os.path.samestat(now, info)


def _read_one(path: Path) -> tuple[bytes | None, str, str]:
    """The bytes of one file, opened with `O_NOFOLLOW` on its real path and
    checked on the open descriptor; or `(None, rule, why)`. With no
    `O_NOFOLLOW`, a check before the open and a same-file check after it."""
    real = os.path.realpath(path)
    # No follow of a last link, and no wait on a pipe: `fstat` then says
    # what the descriptor is. `O_BINARY` (Windows): the bytes as they are,
    # with no line-end change.
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if not nofollow and _is_link(real):
        return None, READ_FAILED, "could not be opened"
    try:
        fd = os.open(real, flags)
    except OSError:
        return None, READ_FAILED, "could not be opened"
    try:
        info = os.fstat(fd)
        if not nofollow and not _same_file(real, info):
            return None, READ_FAILED, "could not be opened"
        if not stat.S_ISREG(info.st_mode):
            return None, FILE_REFUSED, "is not a regular file"
        if info.st_nlink > 1:
            return (
                None,
                FILE_REFUSED,
                (f"has {info.st_nlink} hard links — another path can change it"),
            )
        if info.st_size > MAX_FILE_BYTES:
            return None, TOO_LARGE, f"is over {MAX_FILE_BYTES // 2**20} MB"
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                return None, TOO_LARGE, f"is over {MAX_FILE_BYTES // 2**20} MB"
            chunks.append(chunk)
        return b"".join(chunks), "", ""
    except OSError:
        return None, READ_FAILED, "could not be read"
    finally:
        os.close(fd)


def read_parts(found: Scan) -> Read:
    """The parts of a scanned folder, by path, and every failure."""
    result = Read()
    for rel in found.unread:
        result.failures.append((READ_FAILED, f"the folder {rel} could not be listed"))
    parts: list[Part] = []
    total = 0
    for rel, path in found.files:
        payload, rule, why = _read_one(path)
        if payload is None:
            result.failures.append((rule, f"{rel} {why}"))
            continue
        total += len(payload)
        parts.append(Part(rel, payload))
    if total > MAX_ITEM_BYTES:
        result.failures.append(
            (TOO_LARGE, f"the definition is over {MAX_ITEM_BYTES // 2**20} MB")
        )
    result.parts = tuple(parts)
    return result


def definition_hash(parts: tuple[Part, ...]) -> str:
    """One hash of the whole definition: every path and every byte."""
    digest = hashlib.sha256()
    for part in sorted(parts, key=lambda p: p.path):
        digest.update(part.path.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(part.payload).digest())
    return f"sha256:{digest.hexdigest()}"


def definition_format(item_type: str, parts: tuple[Part, ...]) -> str | None:
    """The `format` of the definition, from its parts. `None`: the API's own
    default (a notebook in Fabric Git source, a pipeline)."""
    paths = {part.path for part in parts}
    in_definition = any(path.startswith("definition/") for path in paths)
    if item_type == TYPE_MODEL:
        if "model.bim" in paths:
            return "TMSL"
        return "TMDL" if in_definition else None
    if item_type == TYPE_REPORT:
        if "report.json" in paths:
            return "PBIR-Legacy"
        return "PBIR" if in_definition else None
    if item_type == TYPE_NOTEBOOK and any(path.endswith(".ipynb") for path in paths):
        return "ipynb"
    return None
