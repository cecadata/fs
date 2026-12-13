"""Local PBIP discovery — what a repo says it publishes.

Purely local (ADR §10): no tenant call happens here, and no file is written.
The names this module returns are one half of the reconcile audit; the other
half comes out of the tenant through `fabric.estate`.

**`.platform` is the source of truth, the folder name is the fallback.** A PBIP
item folder carries a `.platform` file whose `metadata` block holds the exact
`displayName` and `type` a publish will use. That is the name that has to match
the tenant, and it is frequently *not* the folder name — a renamed folder with
an unchanged `.platform` is precisely the drift that produces a duplicate item
on publish. When the file is missing or unreadable, the folder suffix still
identifies the item well enough to audit, and the item is flagged as inferred
rather than dropped.

A malformed `.platform` is a finding, not a crash: the file is read, the failure
is noted by *name*, and discovery continues. A repo with one broken project
still has the rest of its projects worth auditing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from fabricsensei.core.inventory import normalize_name

#: Folder suffix → Fabric item type. `.Dataset` is the pre-rename spelling of a
#: semantic model and still appears in older projects; it publishes as a
#: `SemanticModel`, so it is audited as one.
FOLDER_TYPES: dict[str, str] = {
    ".Report": "Report",
    ".SemanticModel": "SemanticModel",
    ".Dataset": "SemanticModel",
}

#: The Fabric metadata file inside every PBIP item folder.
PLATFORM_FILE = ".platform"

#: Directory names that never hold a PBIP project, skipped so a large repo does
#: not spend a walk inside a virtual environment or a git object store.
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__"})

#: How deep below the root a project folder is looked for. PBIP projects sit at
#: the top of a repo or one folder down in practice; an unbounded walk over a
#: monorepo is a cost with no matching benefit.
MAX_DEPTH = 4


@dataclass(frozen=True)
class LocalItem:
    """One publishable item found on disk.

    `inferred` says the name came from the folder rather than from `.platform`.
    A comparison against the tenant is only as good as the name it used, so the
    weaker source travels with the row instead of being flattened away.
    """

    name: str
    type: str
    path: Path
    inferred: bool = False

    @property
    def key(self) -> tuple[str, str]:
        """The identity a cloud item is matched on: name plus type."""
        return (self.name, self.type)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "type": self.type,
            "path": str(self.path),
            "inferred": self.inferred,
        }


@dataclass(frozen=True)
class LocalProject:
    """Everything one repo directory says it publishes.

    `notes` carries per-file failures — a `.platform` that will not parse, a
    file that will not read. They are findings the caller renders; discovery
    itself never fails over one bad project.
    """

    root: Path
    items: tuple[LocalItem, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def found(self) -> bool:
        return bool(self.items)


@dataclass
class _Accumulator:
    items: list[LocalItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _read_platform(path: Path, notes: list[str]) -> tuple[str, str] | None:
    """`(displayName, type)` out of one `.platform`, or `None`.

    Only the two fields the audit compares on are read. The file's own text is
    never quoted back: it is a project file, and an operator's parser message
    pasted into output is how a path or a connection string ends up on screen.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        notes.append(f"{path.parent.name}: {PLATFORM_FILE} could not be read")
        return None
    metadata = document.get("metadata") if isinstance(document, dict) else None
    if not isinstance(metadata, dict):
        notes.append(f"{path.parent.name}: {PLATFORM_FILE} has no metadata block")
        return None
    name = normalize_name(metadata.get("displayName"))
    item_type = normalize_name(metadata.get("type"))
    if not name or not item_type:
        notes.append(
            f"{path.parent.name}: {PLATFORM_FILE} names no displayName and type"
        )
        return None
    return name, item_type


def _item_for(folder: Path, notes: list[str]) -> LocalItem | None:
    """One PBIP item folder as a `LocalItem`, or `None` when it is not one."""
    folder_type = FOLDER_TYPES.get(folder.suffix)
    if folder_type is None:
        return None
    platform = folder / PLATFORM_FILE
    if platform.is_symlink():
        # Discovery follows nothing it did not open itself. A `.platform` that
        # is a link reads whatever the link currently points at, which is not
        # the file the repo committed and not the name a publish would use.
        notes.append(f"{folder.name}: {PLATFORM_FILE} is a symlink and was not read")
    elif platform.is_file():
        parsed = _read_platform(platform, notes)
        if parsed is not None:
            name, item_type = parsed
            return LocalItem(name=name, type=item_type, path=folder)
    # No usable `.platform`. The folder stem is what the item was called when
    # the folder was made, which is a weaker answer than the file — so it is
    # returned, and marked as the weaker answer.
    return LocalItem(
        name=normalize_name(folder.stem),
        type=folder_type,
        path=folder,
        inferred=True,
    )


def _walk(root: Path, depth: int, found: _Accumulator) -> None:
    try:
        entries = sorted(root.iterdir())
    except OSError:
        found.notes.append(f"{root.name}: directory could not be listed")
        return
    for entry in entries:
        if not entry.is_dir() or entry.is_symlink():
            continue
        item = _item_for(entry, found.notes)
        if item is not None:
            found.items.append(item)
            continue
        if entry.name in SKIP_DIRS or entry.name.startswith("."):
            continue
        if depth < MAX_DEPTH:
            _walk(entry, depth + 1, found)


def discover(root: Path | str) -> LocalProject:
    """Every PBIP item under `root`, deduplicated and sorted.

    Two folders that resolve to the same `(name, type)` are kept as two rows:
    that *is* the local duplicate the audit exists to report, and collapsing it
    here would hide it.
    """
    base = Path(root).expanduser()
    if not base.is_dir():
        return LocalProject(root=base, notes=(f"{base} is not a directory",))
    found = _Accumulator()
    # One symlink rule, stated once: a link the operator **named** is followed,
    # because naming it is the choice; a link discovered during the walk is
    # not. The named root is still reported, because a repo path that is a
    # link is the cloud-drive trap `fs selftest` exists to catch — the audit
    # would otherwise silently reconcile a directory that is not the one on
    # screen.
    if base.is_symlink():
        found.notes.append(
            f"{base} is a symlink; it resolves to {base.resolve()}"
        )
    _walk(base, 0, found)
    return LocalProject(
        root=base,
        items=tuple(sorted(found.items, key=lambda item: (item.type, item.name))),
        notes=tuple(found.notes),
    )
