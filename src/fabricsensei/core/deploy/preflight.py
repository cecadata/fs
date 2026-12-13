"""The preflight rules of `fs deploy --plan` (#79, #113 decision 3).

A failure of any rule refuses the plan: exit 2, no plan hash. Each failure
names its rule, the item, what is wrong, and one fix line. The rules:

- `items`: the folder holds no item folder.
- `platform`: an item folder with no usable `.platform`: no name to match.
- `name`: a deploy by name would make a duplicate. Two local folders with
  one name and type; or no workspace item with the exact name, but one with
  the same `.platform` logicalId, or the same name in another case or
  spacing; or two workspace items with the name and type.
- `symlink`: a link in an item folder whose real path leaves the repo, or
  points nowhere.
- `file`: a file that is not a regular file, or has more than one hard link.
- `read`: a file or a folder of an item that cannot be read.
- `size`: a file over 20 MB, or a definition over 100 MB.
- `datasource`: a model whose M names its data source by a computed value,
  not a literal or a model parameter with a literal value
  (`datasource.check_datasource_static`, #81). The repo stays dev-literal;
  the env swap runs on a staged copy (`params.py`).
- `binding`: a report bound by path to a model that is neither in the
  deploy set nor in the workspace, or by a path that leaves the deploy
  folder.
- `local-changes`: a changed or new file in an item folder that is sent.
- `portal-changes`: a workspace item changed after the last `fs` deploy of
  it, by someone else. `--take-over-portal-changes` turns it into a `⚠` row.

All the words a person sees are here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

#: The rule names, as `failures[].rule` holds them.
RULE_ITEMS = "items"
RULE_PLATFORM = "platform"
RULE_NAME = "name"
RULE_SYMLINK = "symlink"
RULE_FILE = "file"
RULE_READ = "read"
RULE_SIZE = "size"
RULE_DATASOURCE = "datasource"
RULE_BINDING = "binding"
RULE_LOCAL_CHANGES = "local-changes"
RULE_PORTAL_CHANGES = "portal-changes"
RULE_IGNORED = "ignored"
RULE_CLIENT = "client"

IGNORED = "{count} file(s) git ignores would be sent from {folder}: {paths}"
FIX_IGNORED = (
    "take the ignored files out of the item folder, or commit them, then plan "
    "again"
)
OTHER_CLIENT = "the folder is linked to client {owner}, not {client}"
FIX_OTHER_CLIENT = (
    "deploy from the repo of {client}, or link this folder to {client} with "
    "`fs clients edit {client} --repo <folder>`"
)

NO_ITEMS = (
    "no item folder under the deploy folder (.SemanticModel, .Report, "
    ".Notebook, .DataPipeline)"
)
FIX_NO_ITEMS = "pass --path <the folder that holds the item folders>"
FIX_PLATFORM = (
    "add a .platform with metadata.type and metadata.displayName "
    "(PBI Desktop and Fabric Git write one)"
)
LOCAL_TWINS = "{count} folders deploy under this name: {folders}"
FIX_LOCAL_TWINS = "give each folder its own displayName in .platform"
SAME_LOGICAL_ID = (
    "the workspace item with its logicalId is named {cloud!r} — a deploy by "
    "name would make a duplicate"
)
OTHER_SPELLING = (
    "the workspace holds {word} {cloud!r}, the same name in another case or "
    "spacing — a deploy would make a duplicate"
)
FIX_RENAME = (
    "set displayName in {folder}/.platform to {cloud!r}, or rename the "
    "workspace item to {name!r}"
)
CLOUD_TWINS = (
    "the workspace holds {count} items with this name and type — fs cannot "
    "tell which one to update"
)
FIX_CLOUD_TWINS = "rename or remove the extra workspace items, then plan again"
LINK_LEAVES = "{path} is a symlink that leaves the repo or points nowhere"
FIX_LINK = "replace the link with the file itself, inside the repo"
#: The fix of each failure of a file read (`local.read_parts`), by rule.
FIX_READ = {
    RULE_FILE: "keep one plain copy of the file in the repo: no hard link, no "
    "device or pipe",
    RULE_READ: "check the permissions of the file or folder, then plan again",
    RULE_SIZE: "keep each file under 20 MB and each item under 100 MB",
}
OUTSIDE = (
    "it is bound by path to {path}, which is outside the deploy folder"
)
FIX_OUTSIDE = (
    "bind the report by a relative path inside the repo, or by connection"
)
FIX_SOURCE = (
    "write the dev server and database as text in the call, or as a model "
    "parameter with a text value — parameter.yml swaps them on a staged copy, "
    "never on the repo"
)
NO_PBIR = "definition.pbir could not be read"
FIX_PBIR = "fix definition.pbir: it is JSON with a datasetReference"
UNBOUND = (
    "it is bound by path to {path}, which is not in the deploy set and not "
    "in the workspace"
)
FIX_UNBOUND = (
    "add that model folder to the repo, deploy the model first, or bind the "
    "report by connection"
)
LOCAL_CHANGES = "{count} file(s) changed and not committed in {folder}"
FIX_LOCAL_CHANGES = "commit the changes, then plan again"
GIT_UNREAD = "git status could not be read, so changed files cannot be ruled out"
FIX_GIT_UNREAD = "run git status in the repo, fix what it says, then plan again"
PORTAL_CHANGES = "changed in the workspace {when} by {who}, after the last fs deploy"
#: The wording of the v0.6 screen lock (#149).
FIX_PORTAL_CHANGES = (
    "portal changes — run fs deploy --plan {scope} --take-over-portal-changes"
)


@dataclass(frozen=True)
class Failure:
    """One preflight failure: the rule, the item, what, and the fix."""

    rule: str
    item: str
    message: str
    fix: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "item": self.item,
            "message": self.message,
            "fix": self.fix,
        }


# -- the binding of a report --------------------------------------------------


@dataclass(frozen=True)
class Reference:
    """The `datasetReference` of a `definition.pbir`: `by_path` is the
    relative folder of the model, or `""` for a report bound by connection."""

    by_path: str = ""
    by_connection: bool = False


def read_reference(payload: bytes) -> Reference | None:
    """The reference in a `definition.pbir`, or `None` when it cannot be
    read."""
    try:
        document = json.loads(payload.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    reference = document.get("datasetReference") if isinstance(document, dict) else None
    if not isinstance(reference, dict):
        return None
    by_path = reference.get("byPath")
    if isinstance(by_path, dict) and isinstance(by_path.get("path"), str):
        return Reference(by_path=by_path["path"])
    if isinstance(reference.get("byConnection"), dict):
        return Reference(by_connection=True)
    return None


def bound_by_connection(payload: bytes, model_id: str) -> bytes:
    """`definition.pbir` bound to the model `model_id` in the workspace, in
    the shape of the Fabric report definition docs. The `$schema` and the
    `version` of the file are kept."""
    document = json.loads(payload.decode("utf-8-sig"))
    document["datasetReference"] = {
        "byConnection": {"connectionString": f"semanticmodelid={model_id}"}
    }
    return (json.dumps(document, indent=2) + "\n").encode("utf-8")
