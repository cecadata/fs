"""Inventory and reconcile — cloud rows in, findings out.

Pure logic (ADR §2): nothing here opens a socket. `fabric.estate` hands this
module rows it already read, and this module decides what they mean.

**The audit is about names, because publishing is about names.** A deploy
matches a local project to a tenant item by display name and type. A local
rename that never reached the tenant does not fail — it publishes a *second*
item beside the first, and the estate carries a duplicate nobody sees until a
report points at the wrong model. So the four findings this module produces are
the four ways that binding breaks:

- `missing` — a local project has no item in the tenant,
- `extra` — a tenant item has no local project,
- `duplicate` — two tenant items share one name and type,
- `owner_drift` — an item's `configuredBy` is not the expected owner.

**Severity is not the same question as exit code.** A finding is an answer, so
findings exit `1` (ADR §4). Exit `2` is reserved for a workspace that could not
be read at all — a question the caller asked and this module could not answer.
`AuditResult` keeps the two apart rather than summing them.
"""

from __future__ import annotations

import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fabricsensei.core.pbip import LocalItem

#: Finding kinds. Stable strings: they are part of the `--json` contract.
FINDING_MISSING = "missing"
FINDING_EXTRA = "extra"
FINDING_DUPLICATE = "duplicate"
FINDING_OWNER_DRIFT = "owner_drift"

FINDINGS = (
    FINDING_MISSING,
    FINDING_EXTRA,
    FINDING_DUPLICATE,
    FINDING_OWNER_DRIFT,
)

#: Item types a local PBIP project can publish. A tenant workspace holds far
#: more than this — lakehouses, pipelines, notebooks — and none of it has a
#: local counterpart, so `extra` is only claimed for types a repo could own.
PUBLISHABLE_TYPES = frozenset({"Report", "SemanticModel"})
_PUBLISHABLE_FOLDED = frozenset(name.casefold() for name in PUBLISHABLE_TYPES)

#: Types the datasets endpoint can report a `configuredBy` for. Owners are
#: merged by item id, and an id is not a type: without this guard an id
#: collision would attach a semantic model's owner to a report and invent
#: drift on an item whose owner was never read.
OWNED_TYPES = frozenset({"SemanticModel"})
_OWNED_FOLDED = frozenset(name.casefold() for name in OWNED_TYPES)


def normalize_name(value: Any) -> str:
    """One item or workspace name, in the form every comparison uses.

    Two normalizations, both of which decide matches:

    - **NFC.** A name typed on macOS commonly arrives decomposed (`e` + a
      combining acute) while the same name from the tenant arrives composed.
      They render identically and compare unequal, which would report one item
      as both `missing` and `extra`.
    - **Trim.** A trailing space in a folder name or a `.platform` value is
      invisible on screen and fatal to an equality test.

    Casing is deliberately *not* folded here: the stored name is what gets
    rendered, and only the comparison key is folded (`fold_key`).
    """
    if value is None:
        return ""
    return unicodedata.normalize("NFC", str(value)).strip()


def fold_key(key: tuple[str, str]) -> tuple[str, str]:
    """The `(name, type)` identity two items are the same under.

    Normalization lives **here**, in the key, rather than only in the two
    constructors that happen to build rows today. An identity that depends on
    every caller having normalized first is an identity that breaks the first
    time someone builds a row another way.

    Case-insensitive on both halves: a tenant will not hold two items whose
    names differ only in case, so a case difference is the same item — and a
    type spelled `semanticmodel` is the same type as `SemanticModel`.
    """
    return (
        normalize_name(key[0]).casefold(),
        normalize_name(key[1]).casefold(),
    )


def is_publishable(item_type: str) -> bool:
    """Whether a type is one a local PBIP project could own."""
    return item_type.casefold() in _PUBLISHABLE_FOLDED


class _Named(Protocol):
    """The shape `duplicates` needs: anything carrying a `(name, type)` key."""

    name: str
    type: str

    @property
    def key(self) -> tuple[str, str]: ...


def _text(value: Any) -> str:
    return normalize_name(value)


def _moment(value: Any) -> datetime | None:
    """An ISO timestamp out of a tenant row, or `None` when it is not one."""
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class WorkspaceInfo:
    """One workspace as the tenant describes it."""

    id: str
    name: str
    capacity_id: str = ""
    description: str = ""
    type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "capacity_id": self.capacity_id,
            "description": self.description,
            "type": self.type,
        }


@dataclass(frozen=True)
class ItemInfo:
    """One item in a workspace, with whatever ownership metadata was read.

    `owner` is `configuredBy` from the Power BI datasets API. The Fabric items
    API does not return it, so it is absent for anything that is not a semantic
    model — absent, not empty-therefore-drifted (ADR §6, partial data).
    """

    id: str
    name: str
    type: str
    workspace_id: str = ""
    description: str = ""
    owner: str | None = None
    modified_utc: datetime | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.name, self.type)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "workspace_id": self.workspace_id,
            "description": self.description,
            "owner": self.owner,
            "modified_utc": (
                self.modified_utc.isoformat() if self.modified_utc else None
            ),
        }


def parse_workspaces(rows: Iterable[Mapping[str, Any]]) -> tuple[WorkspaceInfo, ...]:
    """Recorded or live workspace rows as `WorkspaceInfo`.

    A row with no id is dropped: an id is what identifies a workspace, and a
    row without one cannot be linked, listed, or read.
    """
    parsed = [
        WorkspaceInfo(
            id=_text(row.get("id")),
            name=_text(row.get("displayName") or row.get("name")),
            capacity_id=_text(row.get("capacityId")),
            description=_text(row.get("description")),
            type=_text(row.get("type")),
        )
        for row in rows
        if _text(row.get("id"))
    ]
    return tuple(sorted(parsed, key=lambda w: (w.name.lower(), w.id)))


def parse_items(
    rows: Iterable[Mapping[str, Any]],
    *,
    workspace_id: str = "",
    owners: Mapping[str, str] | None = None,
) -> tuple[ItemInfo, ...]:
    """Item rows as `ItemInfo`, with owners merged in by item id.

    `owners` is the `{dataset id: configuredBy}` map the datasets endpoint
    produced. An item the map does not name keeps `owner=None` — unknown, which
    the audit treats differently from a mismatch.
    """
    lookup = {key: value for key, value in (owners or {}).items() if value}

    def owner_for(item_id: str, item_type: str) -> str | None:
        # Owners come from one endpoint that lists semantic models only, so an
        # id that matches on any other type is a collision, not an owner.
        if item_type.casefold() not in _OWNED_FOLDED:
            return None
        return lookup.get(item_id)

    parsed = []
    for row in rows:
        item_id = _text(row.get("id"))
        if not item_id:
            continue
        item_type = _text(row.get("type"))
        parsed.append(
            ItemInfo(
                id=item_id,
                name=_text(row.get("displayName") or row.get("name")),
                type=item_type,
                workspace_id=_text(row.get("workspaceId")) or workspace_id,
                description=_text(row.get("description")),
                owner=owner_for(item_id, item_type),
                modified_utc=_moment(
                    row.get("lastUpdatedDate") or row.get("modifiedDate")
                ),
            )
        )
    return tuple(sorted(parsed, key=lambda i: (i.type, i.name.casefold(), i.id)))


def parse_owners(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """`{dataset id: configuredBy}` out of the datasets endpoint."""
    return {
        _text(row.get("id")): _text(row.get("configuredBy"))
        for row in rows
        if _text(row.get("id")) and _text(row.get("configuredBy"))
    }


def parse_report_models(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """`{report id: datasetId}` out of the reports endpoint.

    A report with no `datasetId` is left out rather than mapped to an empty
    string: a paginated report frequently has none, and "this report reads no
    model" and "this report reads the model called nothing" are different
    claims. An absent key is the first one, and the pane renders it as unknown.
    """
    return {
        _text(row.get("id")): _text(row.get("datasetId"))
        for row in rows
        if _text(row.get("id")) and _text(row.get("datasetId"))
    }


def type_counts(items: Sequence[ItemInfo]) -> dict[str, int]:
    """How many of each item type a workspace holds. Sorted for a stable JSON."""
    counted = Counter(item.type or "unknown" for item in items)
    return dict(sorted(counted.items()))


def duplicates(items: Sequence[_Named]) -> dict[tuple[str, str], list[_Named]]:
    """Every `(name, type)` a collection holds more than once.

    Grouped on the **folded** key, because `Sales` and `SALES` publish to the
    same item and a case-sensitive grouping would report the pair as clean.
    The returned key is the first row's own spelling, so what is rendered is a
    name that actually exists rather than a lowercased reconstruction.

    Takes any sequence carrying a `(name, type)` key, so the same check runs
    over tenant items and over local projects — two local folders that publish
    under one name are the same collision, found before it reaches a tenant.
    """
    grouped: dict[tuple[str, str], list[_Named]] = defaultdict(list)
    for item in items:
        grouped[fold_key(item.key)].append(item)
    return {rows[0].key: rows for rows in grouped.values() if len(rows) > 1}


# -- the audit ----------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One reconcile finding. Every field is renderable and JSON-stable."""

    kind: str
    name: str
    type: str
    workspace: str
    detail: str = ""
    item_id: str = ""
    local_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "type": self.type,
            "workspace": self.workspace,
            "detail": self.detail,
            "item_id": self.item_id,
            "local_path": self.local_path,
        }


@dataclass(frozen=True)
class AuditResult:
    """What one workspace's reconcile produced.

    `findings` and `unreadable` are separate because their exit codes are
    (ADR §4): findings are answers, an unreadable workspace is a question that
    went unanswered.
    """

    workspace: str
    workspace_id: str = ""
    findings: tuple[Finding, ...] = ()
    local_count: int = 0
    cloud_count: int = 0
    owner_checked: bool = False
    notes: tuple[str, ...] = ()

    def of_kind(self, kind: str) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.kind == kind)

    @property
    def counts(self) -> dict[str, int]:
        """Findings per kind, every kind present so the shape never varies."""
        return {kind: len(self.of_kind(kind)) for kind in FINDINGS}

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "workspace_id": self.workspace_id,
            "local_count": self.local_count,
            "cloud_count": self.cloud_count,
            "owner_checked": self.owner_checked,
            "counts": self.counts,
            "findings": [finding.to_dict() for finding in self.findings],
            "notes": list(self.notes),
        }


def _sort_key(finding: Finding) -> tuple[int, str, str]:
    return (FINDINGS.index(finding.kind), finding.type, finding.name.lower())


def audit(
    *,
    workspace: str,
    workspace_id: str = "",
    local: Sequence[LocalItem],
    cloud: Sequence[ItemInfo],
    expected_owner: str | None = None,
    notes: Sequence[str] = (),
) -> AuditResult:
    """Reconcile one workspace's local projects against its tenant items.

    Matching is on `(display name, type)`, case-insensitively — a tenant will
    not hold two items whose names differ only in case, so a case difference is
    the same item, not a missing one.

    `extra` is only claimed for `PUBLISHABLE_TYPES`. A lakehouse in a workspace
    is not an item a PBIP repo forgot to commit, and reporting it as one would
    bury the findings that matter under every non-report artifact in the
    estate.
    """
    findings: list[Finding] = []
    cloud_keys = {fold_key(item.key) for item in cloud}
    local_keys = {fold_key(item.key) for item in local}

    for item in local:
        if fold_key(item.key) not in cloud_keys:
            detail = "not published to this workspace"
            if item.inferred:
                detail += "; name inferred from the folder, not .platform"
            findings.append(
                Finding(
                    kind=FINDING_MISSING,
                    name=item.name,
                    type=item.type,
                    workspace=workspace,
                    detail=detail,
                    local_path=str(item.path),
                )
            )

    for item in cloud:
        if not is_publishable(item.type):
            continue
        if fold_key(item.key) not in local_keys:
            findings.append(
                Finding(
                    kind=FINDING_EXTRA,
                    name=item.name,
                    type=item.type,
                    workspace=workspace,
                    detail="in the tenant with no local project",
                    item_id=item.id,
                )
            )

    for (name, item_type), rows in sorted(duplicates(cloud).items()):
        findings.append(
            Finding(
                kind=FINDING_DUPLICATE,
                name=name,
                type=item_type,
                workspace=workspace,
                detail=f"{len(rows)} items in the tenant share this name and type",
                item_id=", ".join(sorted(row.id for row in rows)),
            )
        )

    # A local collision is the same fault one step earlier: two folders that
    # publish under one name will collapse into one item, or race to overwrite
    # each other. It is found here, before a deploy discovers it.
    for (name, item_type), rows in sorted(duplicates(local).items()):
        findings.append(
            Finding(
                kind=FINDING_DUPLICATE,
                name=name,
                type=item_type,
                workspace=workspace,
                detail=(
                    f"{len(rows)} local projects publish under this name and type"
                ),
                local_path=", ".join(sorted(str(row.path) for row in rows)),
            )
        )

    wanted = normalize_name(expected_owner).casefold()
    if wanted:
        for item in cloud:
            # `None` is "the tenant did not say", which is not drift. Only an
            # owner we actually read and that disagrees is a finding.
            if item.owner is None:
                continue
            if normalize_name(item.owner).casefold() != wanted:
                findings.append(
                    Finding(
                        kind=FINDING_OWNER_DRIFT,
                        name=item.name,
                        type=item.type,
                        workspace=workspace,
                        detail=f"owned by {item.owner}, expected {expected_owner}",
                        item_id=item.id,
                    )
                )

    return AuditResult(
        workspace=workspace,
        workspace_id=workspace_id,
        findings=tuple(sorted(findings, key=_sort_key)),
        local_count=len(local),
        cloud_count=len(cloud),
        owner_checked=bool(wanted),
        notes=tuple(notes),
    )
