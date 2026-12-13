"""The item plan: each local item against the workspace, and the preflight.

`build` is pure. It takes the local items, the cloud item rows (or `None` for
the local half only), the last `fs` deploy of each item (from the write
journal) and the git state, and returns a `DeployPlan`: the item rows in
deploy order, the preflight failures, and the `⚠` rows.

**The match.** Names are compared folded (`local.fold`: NFKC, no format
characters, one space, no case). A local item matches the workspace item of
its type with the exact display name. A second workspace item with the same
folded name is a `name` failure, also next to an exact match. No exact
match, but an item of the type with the same `.platform` logicalId or the
same folded name, is a `name` failure too: a create would make a duplicate.
No match at all: create.

**The action.** `create` (no workspace item: a new id), `update` (the id is
held), `skip`. The tenant's definition is not read: "Get Item Definition" is
a POST, and a plan sends nothing. So a skip needs all of: a journal row of
the last `fs` deploy of the item with the same hash and the same item id,
and a change time from the tenant that is not after it. With no change time
(the Fabric item list gives none) the item is an `update`, with a `⚠` row:
its state in the workspace is unknown, and the update replaces it.

**Drift** (#113 decision 3). A changed file that is sent refuses the plan. A
workspace item whose change time is after the last `fs` deploy of it refuses
the plan, unless the person takes the change over: then it is a `⚠` row,
and the plan digest binds it. HEAD not pushed is a `⚠` row.

**The order.** Notebooks, pipelines, models, then reports: a model before
the reports bound to it. A report bound by path to a model gets the model's
id (`byConnection`): a model in the workspace, or a model of the deploy set
that is held. A report bound to a model that this deploy creates leaves the
plan, with a `⚠` row: its body cannot be sent before the model has an id.
Plan again after the deploy. A `byPath` that is absolute or leaves the
deploy folder is a `binding` failure.

**Logical ids** (#80). A notebook or a pipeline that names the logicalId of
another item of the repo is sent with that item's id in the workspace, with
a `⚠` row. When this deploy creates that item, its id is not known yet: the
item that names it leaves the plan with a `⚠` row, as a waiting report does.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fabricsensei.core.deploy import preflight as rules
from fabricsensei.core.deploy.datasource import check_datasource_static
from fabricsensei.core.deploy.git import GitState
from fabricsensei.core.deploy.local import (
    TYPE_MODEL,
    TYPE_NOTEBOOK,
    TYPE_PIPELINE,
    TYPE_REPORT,
    ZERO_ID,
    LocalItem,
    Part,
    definition_format,
    definition_hash,
    fold,
    inside,
    is_sent_path,
    read_parts,
    scan,
)
from fabricsensei.core.fleet import DRIFT_SKEW_SECONDS
from fabricsensei.core.inventory import normalize_name
from fabricsensei.core.pbip import PLATFORM_FILE
from fabricsensei.core.redact import redact_text

ACTION_CREATE = "create"
ACTION_UPDATE = "update"
ACTION_SKIP = "skip"

#: The deploy order: a model before the reports bound to it.
DEPLOY_ORDER = (TYPE_NOTEBOOK, TYPE_PIPELINE, TYPE_MODEL, TYPE_REPORT)

#: The value before a create, and before an update with no journal row.
ABSENT = "absent"
UNKNOWN = "unknown"

#: How far a change time may pass the journal row of the deploy that made it.
DRIFT_SKEW = timedelta(seconds=DRIFT_SKEW_SECONDS)

#: The `⚠` rows.
NOT_PUSHED = "HEAD {head} is not pushed — the journal keeps the commit sha"
NO_UPSTREAM = "HEAD {head} has no upstream branch — the journal keeps the commit sha"
NO_HEAD = "the repo has no commit yet — the journal keeps no commit sha"
NO_REPO = "the deploy folder is {problem} — the journal keeps no commit sha"
TAKEN_OVER = "portal changes taken over · {label} · changed {when} by {who}"
STATE_UNKNOWN = "{label}: portal state unknown — this update replaces it"
WAITS = (
    "report {name} waits for model {model} — run fs deploy --plan again after "
    "this deploy"
)
#: A notebook or a pipeline that names another item of the repo by its
#: logicalId (#80): sent with that item's id in the workspace, or it waits.
LOGICAL_SWAP = "{label} names {other} by its logicalId — sent with its id {item_id}"
WAITS_FOR = (
    "{label} waits for {other} — run fs deploy --plan again after this deploy"
)

#: The name of the binding part of a report.
PBIR = "definition.pbir"


def _moment(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def when_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True)
class CloudItem:
    """One row of the workspace item list. The change time and its author
    are kept when the row has them; the Fabric item list has neither."""

    id: str
    name: str
    type: str
    logical_id: str = ""
    modified_utc: datetime | None = None
    modified_by: str = ""


def parse_cloud(rows: Iterable[Mapping[str, Any]]) -> tuple[CloudItem, ...]:
    """The rows of "List Items" as `CloudItem`s. A row with no id is left
    out. The author is tenant text: redacted. A name is redacted where it is
    printed (`shown`)."""
    items = []
    for row in rows:
        item_id = normalize_name(row.get("id"))
        if not item_id:
            continue
        logical = normalize_name(row.get("logicalId")).lower()
        who = row.get("modifiedBy")
        if isinstance(who, Mapping):
            who = who.get("displayName")
        items.append(
            CloudItem(
                id=item_id,
                name=normalize_name(row.get("displayName")),
                type=normalize_name(row.get("type")),
                logical_id="" if logical == ZERO_ID else logical,
                modified_utc=_moment(
                    row.get("lastUpdatedDate")
                    or row.get("modifiedDateTime")
                    or row.get("modifiedDate")
                ),
                modified_by=redact_text(normalize_name(who)) if who else "",
            )
        )
    return tuple(items)


def shown(name: str) -> str:
    """A tenant name as `fs` prints it: redacted (`core.redact`)."""
    return redact_text(name)


@dataclass(frozen=True)
class Deployed:
    """The last `fs` deploy of one item: the hash it sent, the item id it
    sent to (`""` for a create), and when."""

    definition_hash: str
    when: datetime
    item_id: str = ""

    @property
    def value(self) -> str:
        return journal_value(self.definition_hash, self.item_id)


def journal_value(digest: str, item_id: str) -> str:
    """What the journal keeps of one item: `<hash>@<item id>`, or the hash
    alone for a create (the id comes from the tenant)."""
    return f"{digest}@{item_id}" if item_id else digest


def last_deploys(rows: Iterable[Mapping[str, Any]]) -> dict[str, Deployed]:
    """Per item label, the last `done` deploy row that changed it, from the
    write journal in id order. A row keeps the whole plan's old and new
    values: an item whose value did not change in that run (a skip) keeps
    its older row."""
    found: dict[str, Deployed] = {}
    for row in rows:
        if row.get("status") != "done":
            continue
        try:
            old = json.loads(row.get("old_value") or "{}")
            new = json.loads(row.get("new_value") or "{}")
        except ValueError:
            continue
        when = _moment(row.get("finished_utc") or row.get("started_utc"))
        if when is None or not isinstance(new, dict) or not isinstance(old, dict):
            continue
        for label, after in new.items():
            text = str(after)
            if text.startswith("sha256:") and old.get(label) != after:
                digest, _, item_id = text.partition("@")
                found[label] = Deployed(digest, when, item_id)
    return found


@dataclass(frozen=True)
class Binding:
    """Where a report is bound: the model, its id, and whether the model is
    in the deploy set or only in the workspace."""

    model: str
    model_id: str
    source: str
    path: str

    @property
    def pending(self) -> bool:
        return not self.model_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "model_id": self.model_id or None,
            "source": self.source,
        }


@dataclass(frozen=True)
class ItemPlan:
    """One item of the plan."""

    item: LocalItem
    action: str
    item_id: str
    parts: tuple[Part, ...]
    definition_hash: str
    before: str
    binding: Binding | None = None

    @property
    def label(self) -> str:
        return self.item.label

    @property
    def id_held(self) -> bool:
        return self.action != ACTION_CREATE

    @property
    def after(self) -> str:
        """The value the journal keeps for this item."""
        return journal_value(self.definition_hash, self.item_id)

    @property
    def format(self) -> str | None:
        return definition_format(self.item.type, self.parts)

    def definition(self) -> dict[str, Any]:
        """The `definition` object of the request body."""
        body: dict[str, Any] = {"parts": [part.body() for part in self.parts]}
        if self.format:
            body["format"] = self.format
        return body

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.item.type,
            "name": self.item.name,
            "folder": self.item.rel,
            "action": self.action,
            "item_id": self.item_id or None,
            "id_held": self.id_held,
            "parts": len(self.parts),
            "part_paths": [part.path for part in self.parts],
            "definition_hash": self.definition_hash,
            "binding": self.binding.to_dict() if self.binding else None,
            "preflight": "pass",
        }


@dataclass(frozen=True)
class DeployPlan:
    items: tuple[ItemPlan, ...]
    failures: tuple[rules.Failure, ...]
    warnings: tuple[str, ...]
    #: The commit the journal will keep, or `""`.
    head: str = ""
    #: The labels of the items left out until the next plan: a report whose
    #: model, or an item whose logicalId target, this deploy creates.
    waiting: tuple[str, ...] = ()


def _git_rows(git: GitState) -> list[str]:
    if not git.repo:
        return [NO_REPO.format(problem=git.problem or "not in a git repo")]
    if not git.head:
        return [NO_HEAD]
    head = git.head[:7]
    if not git.upstream:
        return [NO_UPSTREAM.format(head=head)]
    return [] if git.pushed else [NOT_PUSHED.format(head=head)]


def _local_changes(items: Sequence[LocalItem], git: GitState) -> list[rules.Failure]:
    """A changed file that is sent (`local.is_sent_path`) refuses the plan.
    A change under `.pbi/` does not."""
    if not git.repo:
        return []
    if git.problem or git.toplevel is None:
        return [
            rules.Failure(
                rules.RULE_LOCAL_CHANGES, "", rules.GIT_UNREAD, rules.FIX_GIT_UNREAD
            )
        ]
    top = Path(os.path.realpath(git.toplevel))
    failures = []
    for item in items:
        try:
            folder = Path(os.path.realpath(item.folder)).relative_to(top).as_posix()
        except ValueError:
            continue
        count = sum(
            1
            for path in git.changed
            if path.startswith(f"{folder}/")
            and is_sent_path(path.removeprefix(f"{folder}/"))
        )
        if count:
            failures.append(
                rules.Failure(
                    rules.RULE_LOCAL_CHANGES,
                    item.label,
                    rules.LOCAL_CHANGES.format(count=count, folder=item.rel),
                    rules.FIX_LOCAL_CHANGES,
                )
            )
    return failures


def _ignored_files(
    on_disk: Mapping[LocalItem, list[tuple[str, Path]]],
    git: GitState,
    ignored: Callable[[Sequence[Path]], frozenset[Path] | None] | None,
) -> list[rules.Failure]:
    """A file git ignores is not in the repo, so it is not sent: it refuses
    the plan. With no git repo there is nothing to ask."""
    if ignored is None or not git.repo:
        return []
    paths = [path for files in on_disk.values() for _, path in files]
    if not paths:
        return []
    hits = ignored(paths)
    if hits is None:
        return [
            rules.Failure(
                rules.RULE_IGNORED, "", rules.GIT_UNREAD, rules.FIX_GIT_UNREAD
            )
        ]
    failures = []
    for item, files in on_disk.items():
        names = [rel for rel, path in files if path in hits]
        if names:
            shown_names = ", ".join(names[:5]) + (" …" if len(names) > 5 else "")
            failures.append(
                rules.Failure(
                    rules.RULE_IGNORED,
                    item.label,
                    rules.IGNORED.format(
                        count=len(names), folder=item.rel, paths=shown_names
                    ),
                    rules.FIX_IGNORED,
                )
            )
    return failures


def _rename(item: LocalItem, template: str, cloud: CloudItem) -> rules.Failure:
    return rules.Failure(
        rules.RULE_NAME,
        item.label,
        template.format(cloud=shown(cloud.name), word=item.word),
        rules.FIX_RENAME.format(
            folder=item.rel, cloud=shown(cloud.name), name=item.name
        ),
    )


def _match(
    item: LocalItem, cloud: Sequence[CloudItem]
) -> tuple[CloudItem | None, rules.Failure | None]:
    same_type = [c for c in cloud if c.type == item.type]
    folded = [c for c in same_type if fold(c.name) == fold(item.name)]
    exact = [c for c in folded if c.name == item.name]
    other = [c for c in folded if c.name != item.name]
    if other:
        return None, _rename(item, rules.OTHER_SPELLING, other[0])
    if len(exact) > 1:
        message = rules.CLOUD_TWINS.format(count=len(exact))
        return None, rules.Failure(
            rules.RULE_NAME, item.label, message, rules.FIX_CLOUD_TWINS
        )
    if exact:
        return exact[0], None
    logical = item.logical_id
    by_id = [c for c in same_type if logical and c.logical_id == logical]
    if by_id:
        return None, _rename(item, rules.SAME_LOGICAL_ID, by_id[0])
    return None, None


def _model_name(folder: Path) -> str:
    """The name of the model folder a report points at: its `.platform`
    name, or the folder stem."""
    try:
        document = json.loads((folder / ".platform").read_text(encoding="utf-8"))
        name = normalize_name(document["metadata"]["displayName"])
    except (OSError, ValueError, KeyError, TypeError):
        name = ""
    return name or folder.stem


def _bind(
    root: Path,
    report: LocalItem,
    parts: tuple[Part, ...],
    models: Mapping[str, LocalItem],
    matched: Mapping[LocalItem, CloudItem | None],
    cloud: Sequence[CloudItem],
) -> tuple[tuple[Part, ...], Binding | None, rules.Failure | None]:
    """The parts of a report with its binding swapped to a model id, when
    the id is known."""
    pbir = next((part for part in parts if part.path == PBIR), None)
    reference = rules.read_reference(pbir.payload) if pbir else None
    if reference is None or pbir is None:
        return parts, None, rules.Failure(
            rules.RULE_BINDING, report.label, rules.NO_PBIR, rules.FIX_PBIR
        )
    if reference.by_connection:
        return parts, None, None
    target = os.path.normpath(report.folder / reference.by_path)
    real_root = os.path.realpath(root)
    if os.path.isabs(reference.by_path) or not inside(
        os.path.realpath(target), real_root
    ):
        message = rules.OUTSIDE.format(path=reference.by_path)
        return parts, None, rules.Failure(
            rules.RULE_BINDING, report.label, message, rules.FIX_OUTSIDE
        )
    model = models.get(target)
    if model is not None:
        held = matched.get(model)
        model_id = held.id if held else ""
        binding = Binding(model.name, model_id, "deploy", reference.by_path)
    else:
        name = _model_name(Path(target))
        found = [
            c for c in cloud if c.type == TYPE_MODEL and fold(c.name) == fold(name)
        ]
        if len(found) != 1:
            message = rules.UNBOUND.format(path=reference.by_path)
            return parts, None, rules.Failure(
                rules.RULE_BINDING, report.label, message, rules.FIX_UNBOUND
            )
        model_name = shown(found[0].name)
        binding = Binding(model_name, found[0].id, "workspace", reference.by_path)
    if binding.pending:
        return parts, binding, None
    swapped = Part(PBIR, rules.bound_by_connection(pbir.payload, binding.model_id))
    return tuple(swapped if p.path == PBIR else p for p in parts), binding, None


def _sub(pattern: re.Pattern[bytes], item_id: str, payload: bytes) -> bytes:
    """Each match of `pattern` becomes `item_id`, taken as it is: the id is
    tenant text, so it is never read as a replacement template."""
    real = item_id.encode()
    return pattern.sub(lambda _: real, payload)


def _swap_logical_ids(
    parts_of: dict[LocalItem, tuple[Part, ...]],
    matched: Mapping[LocalItem, CloudItem | None],
) -> tuple[list[str], dict[LocalItem, LocalItem]]:
    """The logicalId swap of fabric-cicd (#113 §1, #80). A notebook or a
    pipeline that names another item of the repo by its `.platform`
    logicalId is sent with that item's id in the workspace: every spelling
    of the logicalId, in any case, outside `.platform`, becomes the id. An
    item whose id is not known yet (this deploy creates it) cannot be named:
    the item that names it waits for the next plan.

    Returns the `⚠` rows, and each waiting item with the item it waits for.
    `parts_of` is swapped in place."""
    ids = {item.logical_id: item for item in parts_of if item.logical_id}
    rows: list[str] = []
    waiting: dict[LocalItem, LocalItem] = {}
    for item, parts in list(parts_of.items()):
        if item.type not in (TYPE_NOTEBOOK, TYPE_PIPELINE):
            continue
        swapped = parts
        for logical, other in ids.items():
            if other is item:
                continue
            pattern = re.compile(re.escape(logical.encode()), re.IGNORECASE)
            if not any(
                pattern.search(part.payload)
                for part in swapped
                if part.path != PLATFORM_FILE
            ):
                continue
            held = matched.get(other)
            if held is None:
                waiting.setdefault(item, other)
                continue
            swapped = tuple(
                part
                if part.path == PLATFORM_FILE
                else Part(part.path, _sub(pattern, held.id, part.payload))
                for part in swapped
            )
            rows.append(
                LOGICAL_SWAP.format(
                    label=item.label, other=other.label, item_id=held.id
                )
            )
        parts_of[item] = swapped
    for item, other in waiting.items():
        rows.append(WAITS_FOR.format(label=item.label, other=other.label))
    return rows, waiting


def build(
    *,
    root: Path,
    staged: Path,
    items: Sequence[LocalItem],
    cloud: Sequence[CloudItem] | None,
    deployed: Mapping[str, Deployed],
    git: GitState,
    take_over: bool,
    scope: str,
    ignored: Callable[[Sequence[Path]], frozenset[Path] | None] | None = None,
) -> DeployPlan:
    """The plan. With `cloud` `None`, only the local rules run (and no item
    row is made): the command runs them before it reads the tenant.

    `ignored` says which files git ignores, of the files a deploy would send
    (`None` when git could not say). With no git repo it is not asked."""
    failures: list[rules.Failure] = []
    warnings = _git_rows(git)
    if not items:
        failure = rules.Failure(
            rules.RULE_ITEMS, "", rules.NO_ITEMS, rules.FIX_NO_ITEMS
        )
        return DeployPlan((), (failure,), tuple(warnings))
    for item in items:
        if item.problem:
            failures.append(
                rules.Failure(
                    rules.RULE_PLATFORM,
                    item.label,
                    f"{item.rel}: {item.problem}",
                    rules.FIX_PLATFORM,
                )
            )
    valid = [item for item in items if not item.problem]
    groups: dict[tuple[str, str], list[LocalItem]] = {}
    for item in valid:
        groups.setdefault((item.type, fold(item.name)), []).append(item)
    for twins in groups.values():
        if len(twins) > 1:
            folders = ", ".join(twin.rel for twin in twins)
            failures.append(
                rules.Failure(
                    rules.RULE_NAME,
                    twins[0].label,
                    rules.LOCAL_TWINS.format(count=len(twins), folders=folders),
                    rules.FIX_LOCAL_TWINS,
                )
            )
    parts_of: dict[LocalItem, tuple[Part, ...]] = {}
    #: The files each item sends, on disk in the repo (not the staged copy).
    on_disk: dict[LocalItem, list[tuple[str, Path]]] = {}
    for item in valid:
        found = scan(item.folder, root)
        on_disk[item] = list(found.files)
        if found.escapes:
            for rel in found.escapes:
                path = item.rel if rel == "." else f"{item.rel}/{rel}"
                failures.append(
                    rules.Failure(
                        rules.RULE_SYMLINK,
                        item.label,
                        rules.LINK_LEAVES.format(path=path),
                        rules.FIX_LINK,
                    )
                )
            continue
        if staged != root:
            found = scan(staged / item.rel, staged)
        read = read_parts(found)
        for rule, message in read.failures:
            failures.append(
                rules.Failure(
                    rule, item.label, f"{item.rel}: {message}", rules.FIX_READ[rule]
                )
            )
        parts_of[item] = read.parts
    for item, parts in parts_of.items():
        if item.type != TYPE_MODEL:
            continue
        # The datasource-static rule of #81, on the staged parts: the same
        # check the verify after a publish runs on the tenant's definition.
        texts = {
            part.path: part.payload.decode("utf-8-sig", errors="replace")
            for part in parts
        }
        for finding in check_datasource_static(texts):
            failures.append(
                rules.Failure(
                    rules.RULE_DATASOURCE,
                    item.label,
                    finding.text,
                    rules.FIX_SOURCE,
                )
            )
    failures += _local_changes(valid, git)
    failures += _ignored_files(on_disk, git, ignored)
    if cloud is None or failures:
        return DeployPlan((), tuple(failures), tuple(warnings))

    matched: dict[LocalItem, CloudItem | None] = {}
    for item in valid:
        held, failure = _match(item, cloud)
        if failure is not None:
            failures.append(failure)
        matched[item] = held
    models = {
        os.path.normpath(item.folder): item for item in valid if item.type == TYPE_MODEL
    }
    bindings: dict[LocalItem, Binding | None] = {}
    waiting: set[LocalItem] = set()
    for item in valid:
        if item.type != TYPE_REPORT:
            continue
        parts, binding, failure = _bind(
            root, item, parts_of[item], models, matched, cloud
        )
        if failure is not None:
            failures.append(failure)
        if binding is not None and binding.pending:
            waiting.add(item)
            warnings.append(WAITS.format(name=item.name, model=binding.model))
        parts_of[item] = parts
        bindings[item] = binding
    swaps, waits_for = _swap_logical_ids(parts_of, matched)
    warnings += swaps
    waiting.update(waits_for)

    rows: list[ItemPlan] = []
    for item in valid:
        if item in waiting:
            continue
        parts = parts_of[item]
        digest = definition_hash(parts)
        held = matched[item]
        row = ItemPlan(
            item, ACTION_CREATE, "", parts, digest, ABSENT, bindings.get(item)
        )
        if held is not None:
            last = deployed.get(item.label)
            known = held.modified_utc is not None
            changed = (
                known
                and last is not None
                and held.modified_utc is not None
                and held.modified_utc > last.when + DRIFT_SKEW
            )
            if not known:
                warnings.append(STATE_UNKNOWN.format(label=item.label))
            if changed and held.modified_utc is not None:
                who = held.modified_by or "someone else"
                when = when_text(held.modified_utc)
                if take_over:
                    warnings.append(
                        TAKEN_OVER.format(label=item.label, when=when, who=who)
                    )
                else:
                    failures.append(
                        rules.Failure(
                            rules.RULE_PORTAL_CHANGES,
                            item.label,
                            rules.PORTAL_CHANGES.format(when=when, who=who),
                            rules.FIX_PORTAL_CHANGES.format(scope=scope),
                        )
                    )
            same = (
                last is not None
                and last.definition_hash == digest
                and last.item_id == held.id
            )
            row = replace(
                row,
                action=ACTION_SKIP if same and known and not changed else ACTION_UPDATE,
                item_id=held.id,
                before=last.value if last else UNKNOWN,
            )
        rows.append(row)
    if failures:
        return DeployPlan((), tuple(failures), tuple(warnings))
    rows.sort(
        key=lambda r: (DEPLOY_ORDER.index(r.item.type), r.item.name.casefold())
    )
    left_out = tuple(sorted(item.label for item in waiting))
    return DeployPlan(
        tuple(rows), (), tuple(warnings), head=git.head, waiting=left_out
    )
