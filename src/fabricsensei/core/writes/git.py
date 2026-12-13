"""Sync a workspace with its Git branch (#152): `fs git status|commit|update
<client>/<workspace>`.

The Fabric Git integration API, every path under
`/workspaces/<id>/git/...`:

- "Git - Get Connection" (`GET .../git/connection`): the provider, the
  repository, the branch, the folder and the state. Only a workspace in the
  state `ConnectedAndInitialized` takes a commit or an update. fs never
  connects or initializes one: the plan refuses and names the portal.
- "Git - Get Status" (`GET .../git/status`): `workspaceHead`,
  `remoteCommitHash` and the changed items. A long-running operation: an
  answer of `202` has no body, so the plan refuses (`busy`) and the person
  plans again. The `Location` of a GET is not followed: the gate's reader
  reads only an operation its own send started.
- "Git - Commit To Git" (`POST .../git/commitToGit`): always the `Selective`
  mode, with the ids of the items the plan lists: no other item is sent.
  The tenant commits the CURRENT content of those items, so the `does` line
  says so. A workspace behind its branch (`workspaceHead` is not
  `remoteCommitHash`) refuses the plan (`behind`): update first.
  `workspaceHead` is in the body (the tenant checks it) and in the digest.
- "Git - Update From Git" (`POST .../git/updateFromGit`): `remoteCommitHash`
  and `workspaceHead` in the body and the digest. A conflict refuses the
  plan, unless one documented policy (`conflictResolution`, type
  `Workspace`) is named: `--allow-override` (`PreferRemote`, the Git side
  wins) or `--keep-workspace` (`PreferWorkspace`, the workspace side stays).
  Never both. Each is a `⚠` row and a parameter the digest binds.

**The revision** (so the digest) holds both heads, the identity of the Git
connection (provider, owner or organization, project, repository, branch,
folder) and the state of EVERY changed item, conflicts included. A
reconnect, a new conflict or an item whose state changed between the plan
and the second plan is drift: nothing is sent. What changes in the last
moment between the second plan and the POST cannot be seen: Fabric applies
the conflict policy to the whole workspace, not to a list of items.

Both writes are long-running: a `202` is waited on with the gate's bounded
`poll` (`Sent.location` / `operation_id`, `Retry-After` first), then the Git
status is read back. Every name from the tenant is cut by `core.redact`; a
custom Git domain is never read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from fabricsensei.core import gate, writes
from fabricsensei.core.redact import ID_RE, redact_text
from fabricsensei.core.writes import sql_sync

OPERATION_COMMIT = "workspace.git-commit"
OPERATION_UPDATE = "workspace.git-update"

#: Why a Git write stopped at plan time, as `unanswered` names it.
REFUSED_GIT = "git"
REFUSED_BUSY = "busy"
REFUSED_CONFLICT = "conflict"
REFUSED_ITEM = "item"
REFUSED_AMBIGUOUS = "ambiguous"
REFUSED_MESSAGE = "message"
REFUSED_BEHIND = "behind"
REFUSED_FLAGS = "flags"

#: The connection state that takes a commit or an update.
CONNECTED = "ConnectedAndInitialized"
NOT_CONNECTED = "NotConnected"
#: `conflictType` of no conflict, and of the same change on both sides.
CONFLICT_NONE = "None"
CONFLICT_SAME = "SameChanges"
CONFLICT_BOTH = "Conflict"
#: The longest commit comment the tenant takes.
MESSAGE_MAX = 300
#: The documented policies: `--allow-override` (the Git side wins) and
#: `--keep-workspace` (the workspace side stays).
POLICY = "PreferRemote"
POLICY_KEEP = "PreferWorkspace"
#: The status of an answer that has no result yet.
ACCEPTED = 202

#: The wait on an operation: 90 reads, 10 s apart, 15 minutes at most. The
#: status read after it: 6 reads, while the tenant answers `202`.
POLL_ATTEMPTS = 90
POLL_INTERVAL = 10.0
STATUS_ATTEMPTS = 6

#: The state of a changed item, as `fs git status` names it.
WORD_CONFLICT = "conflict"
WORD_SAME = "same change"
WORD_WORKSPACE = "workspace change"
WORD_REMOTE = "remote change"
WORD_NONE = "no change"

#: Where a person goes in the portal. Words only: no URL, no id.
PORTAL = "the Fabric portal: open the workspace, then Source control"
SETTINGS = "the Fabric portal: Workspace settings, then Git integration"

#: Every line a person sees from these writes, besides the gate's. `{sent}`
#: is ` — nothing was sent` in a plan, and empty in `fs git status`.
NO_GIT = (
    "{where} is not connected to Git{sent}. fs does not connect a workspace: "
    "connect it in " + SETTINGS + "."
)
NOT_INITIALIZED = (
    "{where} is connected to Git but not initialized{sent}. fs does not "
    "initialize a connection: finish it in " + SETTINGS + "."
)
NO_HEAD = "the Git status of {where} names no commit hash{sent}."
BUSY = (
    "Fabric is still working out the Git status of {where}{sent}. "
    "Run the command again in a minute."
)
CONFLICT = (
    "{count} item(s) of {where} conflict with Git: {names} — nothing was sent. "
    "Resolve them in " + PORTAL + "."
)
CONFLICT_UPDATE = (
    " Or run `fs git update {where} --allow-override` (the Git side overwrites "
    "the workspace side) or `--keep-workspace` (the workspace side stays)."
)
BEHIND = (
    "{where} is behind its branch — run fs git update {where} first. "
    "Nothing was sent."
)
BOTH_POLICIES = (
    "--allow-override and --keep-workspace cannot go together — nothing was sent."
)
LONG_MESSAGE = (
    "--message holds {length} characters, and Git takes {limit} at most — "
    "nothing was sent."
)
NO_CHANGE_NAMED = "{where} has no changed item named {name!r} — nothing was sent."
NOT_LOCAL = (
    "{name} has no workspace change to commit (it has a {state}) — "
    "nothing was sent."
)
TWO_NAMED = (
    "{name!r} names more than one changed item: {places} — nothing was sent."
)
NO_ID = "{name} has no item id fs can send — nothing was sent."

COMMIT_DOES = (
    "commit the current content of {count} item(s) of {where} to {repository}, "
    "branch {branch}{folder}"
)
COMMIT_MESSAGE = ": {message!r}"
UPDATE_DOES = (
    "update {where} from {repository}, branch {branch}{folder}, to commit {head}"
)
FOLDER = ", folder {directory}"
COMMIT_BEFORE = "{change} in the workspace"
COMMIT_AFTER = "committed to Git"
WHAT_REMOTE = "remote head"
REMOTE_AFTER = "a new commit"
WHAT_HEAD = "workspace head"
WHAT_NOTHING = "workspace changes"
NOTHING = "none"
UPDATE_BEFORE = "{change} in Git"
CONFLICT_BEFORE = "{remote} in Git, {local} in the workspace"
CONFLICT_AFTER = "taken from Git"
CONFLICT_KEPT = "the workspace side stays"
UPDATE_AFTER = {
    "Added": "added to the workspace",
    "Deleted": "deleted from the workspace",
}
UPDATE_AFTER_DEFAULT = "updated from Git"
OVERRIDE = (
    "--allow-override: Git overwrites the workspace side of {count} item(s) "
    "in conflict: {names}"
)
OVERRIDE_NONE = "--allow-override: no item is in conflict, so it overwrites nothing"
KEEP = (
    "--keep-workspace: the workspace side of {count} item(s) in conflict stays, "
    "and Git's change to each is not taken: {names}"
)
KEEP_NONE = "--keep-workspace: no item is in conflict, so it keeps nothing"
LOCAL_ONLY = (
    "{count} item(s) have workspace changes that are not in Git: {names} — "
    "the update does not commit them"
)

UNMET_ANSWER = "an answer of 200 or 202 (it was {status})"
UNMET_OPERATION = "an operation to wait on (the tenant named none)"
UNMET_RUNNING = "the end of the operation (still running after {minutes} minutes)"
UNMET_ENDED = "operation Succeeded (it ended {ended})"
UNMET_STATUS = "the Git status after the send (Fabric was still working it out)"
UNMET_MOVED = "the remote head moved (it is still {head})"
UNMET_COMMITTED = "{name} has no workspace change left (it still has one)"
UNMET_HEAD = "the workspace head is {want} (it is {got})"
UNMET_UPDATED = "{name} has no remote change left (it still has one)"

#: A commit hash: hex digits only. Anything else is no hash.
_SHA = re.compile(r"[0-9a-fA-F]{7,64}")

Sleep = Callable[[float], None]


def clean(value: Any) -> str:
    """Tenant text as a line shows it: one line, every secret, URL, email
    and host cut (`core.redact`)."""
    return redact_text(" ".join(str(value or "").split()))


def _at(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value


def _text(value: Any, *keys: str) -> str:
    return str(_at(value, *keys) or "").strip()


def sha(value: Any) -> str:
    """A commit hash, in lower case, or `""`."""
    text = str(value or "").strip()
    return text.lower() if _SHA.fullmatch(text) else ""


def short(value: str) -> str:
    """The first 7 digits of a hash, as a person reads it."""
    return value[:7] if value else NOTHING


def _id(value: Any) -> str:
    text = str(value or "").strip()
    return text if ID_RE.fullmatch(text) else ""


def git_path(workspace_id: str, leaf: str) -> str:
    """One path of the Git integration API of one workspace."""
    return f"/workspaces/{writes.seg(workspace_id)}/git/{leaf}"


def connection_path(workspace_id: str) -> str:
    return git_path(workspace_id, "connection")


def status_path(workspace_id: str) -> str:
    return git_path(workspace_id, "status")


# -- the reads ----------------------------------------------------------------


@dataclass(frozen=True)
class GitLink:
    """The Git connection of one workspace ("Git - Get Connection")."""

    state: str
    provider: str = ""
    repository: str = ""
    branch: str = ""
    directory: str = ""
    head: str = ""
    #: What the connection points at, as the tenant gives it: provider,
    #: owner or organization, project, repository, branch, folder. The
    #: digest binds it (never printed): a reconnect is drift.
    identity: tuple[str, ...] = ()

    @property
    def folder(self) -> str:
        """`, folder <f>` for a plan line, or `""` at the repository root."""
        return FOLDER.format(directory=self.directory) if self.directory else ""


#: The keys of the provider details that name the place of a connection.
IDENTITY = (
    "gitProviderType", "ownerName", "organizationName", "projectName",
    "repositoryName", "branchName", "directoryName",
)  # fmt: skip


def link_of(payload: Any) -> GitLink:
    """The connection as fs shows it. The repository is `owner/repo` on
    GitHub and `organization/project/repo` on Azure DevOps. A custom domain
    is never read: it is a host."""
    details = _at(payload, "gitProviderDetails")
    parts = [
        clean(_at(details, key))
        for key in ("ownerName", "organizationName", "projectName", "repositoryName")
        if _text(details, key)
    ]
    return GitLink(
        identity=tuple(_text(details, key) for key in IDENTITY),
        state=_text(payload, "gitConnectionState") or NOT_CONNECTED,
        provider=clean(_at(details, "gitProviderType")),
        repository="/".join(parts),
        branch=clean(_at(details, "branchName")),
        directory=clean(_at(details, "directoryName")),
        head=sha(_at(payload, "gitSyncDetails", "head")),
    )


def link_refusal(link: GitLink, where: str, *, sent: str = "") -> str:
    """Why this connection takes no Git write, or `""`."""
    if link.state == CONNECTED:
        return ""
    if link.state == NOT_CONNECTED or not link.repository:
        return NO_GIT.format(where=where, sent=sent)
    return NOT_INITIALIZED.format(where=where, sent=sent)


@dataclass(frozen=True)
class GitChange:
    """One changed item of the Git status."""

    name: str
    item_type: str
    object_id: str = ""
    logical_id: str = ""
    workspace_change: str = ""
    remote_change: str = ""
    conflict: str = CONFLICT_NONE

    @property
    def label(self) -> str:
        return f"{self.name} ({self.item_type})"

    @property
    def key(self) -> str:
        """The id the verify finds the item by again."""
        return self.object_id or self.logical_id

    @property
    def in_conflict(self) -> bool:
        """`Conflict`, or a type fs does not know with both sides changed."""
        if self.conflict == CONFLICT_BOTH:
            return True
        known = self.conflict in (CONFLICT_NONE, CONFLICT_SAME)
        return not known and bool(self.workspace_change and self.remote_change)

    @property
    def state(self) -> str:
        if self.in_conflict:
            return WORD_CONFLICT
        if self.conflict == CONFLICT_SAME:
            return WORD_SAME
        if self.workspace_change:
            return WORD_WORKSPACE
        if self.remote_change:
            return WORD_REMOTE
        return WORD_NONE

    def identifier(self) -> dict[str, str]:
        """The `ItemIdentifier` of a selective commit."""
        found = {"objectId": self.object_id, "logicalId": self.logical_id}
        return {key: value for key, value in found.items() if value}


@dataclass(frozen=True)
class GitStatus:
    """The Git status of one workspace ("Git - Get Status")."""

    workspace_head: str
    remote_commit: str
    changes: tuple[GitChange, ...] = ()

    @property
    def in_sync(self) -> bool:
        return not self.changes and self.workspace_head == self.remote_commit


def status_of(payload: Any) -> GitStatus:
    """The status as fs shows it, its items sorted by name then type."""
    rows = _at(payload, "changes")
    found = [
        GitChange(
            name=clean(_at(row, "itemMetadata", "displayName")),
            item_type=clean(_at(row, "itemMetadata", "itemType")),
            object_id=_id(_at(row, "itemMetadata", "itemIdentifier", "objectId")),
            logical_id=_id(_at(row, "itemMetadata", "itemIdentifier", "logicalId")),
            workspace_change=clean(_at(row, "workspaceChange")),
            remote_change=clean(_at(row, "remoteChange")),
            conflict=clean(_at(row, "conflictType")),
        )
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping)
    ]
    return GitStatus(
        workspace_head=sha(_at(payload, "workspaceHead")),
        remote_commit=sha(_at(payload, "remoteCommitHash")),
        changes=tuple(
            sorted(found, key=lambda c: (c.name.casefold(), c.item_type, c.key))
        ),
    )


def _names(changes: Sequence[GitChange]) -> str:
    return ", ".join(change.label for change in changes)


def _conflict(conflicts: Sequence[GitChange], where: str) -> str:
    return CONFLICT.format(count=len(conflicts), where=where, names=_names(conflicts))


# -- what both writes share ---------------------------------------------------


def _refuse(reason: str, message: str) -> gate.GateRefused:
    return gate.GateRefused(reason, message)


def _where(target: gate.Target) -> str:
    return f"{target.profile.name}/{target.workspace}"


SENT_NOTHING = " — nothing was sent"


def read_git(target: gate.Target, read: gate.Reader) -> tuple[GitLink, GitStatus]:
    """The connection, then the status: two reads. A workspace that is not
    connected and initialized, a status that is not ready (`202`) and a
    status with no commit hash refuse the plan."""
    where = _where(target)
    link = link_of(read(connection_path(target.workspace_id)))
    refusal = link_refusal(link, where, sent=SENT_NOTHING)
    if refusal:
        raise _refuse(REFUSED_GIT, refusal)
    try:
        status = status_of(read(status_path(target.workspace_id)))
    except gate.GateRefused as exc:
        if exc.status == ACCEPTED:
            raise _refuse(
                REFUSED_BUSY, BUSY.format(where=where, sent=SENT_NOTHING)
            ) from None
        raise
    if not (status.workspace_head and status.remote_commit):
        raise _refuse(REFUSED_GIT, NO_HEAD.format(where=where, sent=SENT_NOTHING))
    return link, status


def wait_operation(
    read: gate.Reader, sent: Sequence[gate.Sent], sleep: Sleep
) -> list[str]:
    """A `200` ended in the call. A `202` is waited on: its `Retry-After`
    first, then one read every `POLL_INTERVAL`, `POLL_ATTEMPTS` at most, a
    throttled read waiting its own `Retry-After`."""
    (answer,) = sent
    if answer.status == 200:
        return []
    if answer.status != ACCEPTED:
        return [UNMET_ANSWER.format(status=answer.status)]
    operation = sql_sync.operation_of(answer)
    if operation is None:
        return [UNMET_OPERATION]
    writes.first_wait(sent, sleep)

    def ended() -> Mapping[str, Any] | None:
        state = read(f"/operations/{operation}")
        if _at(state, "status") in sql_sync.OPERATION_WAITING:
            return None
        return state if isinstance(state, Mapping) else {}

    state = gate.poll(
        writes.patient(ended, sleep),
        attempts=POLL_ATTEMPTS,
        interval=POLL_INTERVAL,
        sleep=sleep,
    )
    if state is None:
        return [UNMET_RUNNING.format(minutes=round(POLL_ATTEMPTS * POLL_INTERVAL / 60))]
    status = _text(state, "status")
    if status != sql_sync.OPERATION_SUCCEEDED:
        code = _text(state, "error", "errorCode")
        ended_as = ", ".join(part for part in (status or "no state", code) if part)
        return [UNMET_ENDED.format(ended=clean(ended_as))]
    return []


def status_after(
    target: gate.Target, read: gate.Reader, sleep: Sleep
) -> GitStatus | None:
    """The status read back. A `202` reads again, `STATUS_ATTEMPTS` at most."""

    def probe() -> GitStatus | None:
        try:
            return status_of(read(status_path(target.workspace_id)))
        except gate.GateRefused as exc:
            if exc.status == ACCEPTED:
                return None
            raise

    return gate.poll(
        writes.patient(probe, sleep),
        attempts=STATUS_ATTEMPTS,
        interval=POLL_INTERVAL,
        sleep=sleep,
    )


def revision(link: GitLink, status: GitStatus) -> str:
    """What the digest binds besides the rows: both heads, the identity of
    the connection, and the state of every changed item, conflicts too."""
    items = [
        [c.object_id, c.logical_id, c.item_type, c.workspace_change,
         c.remote_change, c.conflict]
        for c in status.changes
    ]  # fmt: skip
    return json.dumps(
        {
            "heads": [status.workspace_head, status.remote_commit],
            "connection": list(link.identity),
            "items": items,
        },
        sort_keys=True,
    )


def _keys(value: Any) -> set[str]:
    return {str(key) for key in value} if isinstance(value, list) else set()


# -- commit -------------------------------------------------------------------


@dataclass
class GitCommit:
    """Commit the workspace changes of the target workspace to its branch:
    every item with a workspace change, or the ones `items` names."""

    message: str = ""
    items: tuple[str, ...] = ()
    sleep: Sleep | None = field(default=None, compare=False)

    operation: ClassVar[str] = OPERATION_COMMIT

    @property
    def params(self) -> dict[str, Any]:
        return {"message": self.message, "items": list(self.items)}

    def _chosen(self, changes: Sequence[GitChange], where: str) -> list[GitChange]:
        local = [change for change in changes if change.workspace_change]
        if not self.items:
            return local
        chosen: list[GitChange] = []
        for name in self.items:
            named = [c for c in changes if c.name.casefold() == name.casefold()]
            if not named:
                raise _refuse(
                    REFUSED_ITEM, NO_CHANGE_NAMED.format(where=where, name=name)
                )
            if len(named) > 1:
                raise _refuse(
                    REFUSED_AMBIGUOUS, TWO_NAMED.format(name=name, places=_names(named))
                )
            if not named[0].workspace_change:
                raise _refuse(
                    REFUSED_ITEM,
                    NOT_LOCAL.format(name=named[0].label, state=named[0].state),
                )
            if named[0] not in chosen:
                chosen.append(named[0])
        return sorted(chosen, key=local.index)

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        if len(self.message) > MESSAGE_MAX:
            raise _refuse(
                REFUSED_MESSAGE,
                LONG_MESSAGE.format(length=len(self.message), limit=MESSAGE_MAX),
            )
        where = _where(target)
        link, status = read_git(target, read)
        # A conflict needs a remote change, so a workspace that is not behind
        # has none: `behind` is the rule. The conflict line stays a second
        # guard for a status that names one anyway.
        if status.workspace_head != status.remote_commit:
            raise _refuse(REFUSED_BEHIND, BEHIND.format(where=where))
        conflicts = [change for change in status.changes if change.in_conflict]
        if conflicts:
            raise _refuse(REFUSED_CONFLICT, _conflict(conflicts, where))
        chosen = self._chosen(status.changes, where)
        for change in chosen:
            if not change.key:
                raise _refuse(REFUSED_ITEM, NO_ID.format(name=change.label))
        body: dict[str, Any] = {
            "mode": "Selective",
            "workspaceHead": status.workspace_head,
            "items": [change.identifier() for change in chosen],
        }
        if self.message:
            # The person's own text for Git: sent as typed.
            body["comment"] = self.message
        does = COMMIT_DOES.format(
            count=len(chosen),
            where=where,
            repository=link.repository,
            branch=link.branch,
            folder=link.folder,
        )
        if self.message:
            # The plan, `--json` and the journal show it redacted.
            does += COMMIT_MESSAGE.format(message=redact_text(self.message))
        rows = [
            gate.Change(
                change.label,
                COMMIT_BEFORE.format(change=change.workspace_change),
                COMMIT_AFTER,
            )
            for change in chosen
        ]
        if rows:
            rows.append(
                gate.Change(WHAT_REMOTE, short(status.remote_commit), REMOTE_AFTER)
            )
        else:
            rows.append(gate.Change(WHAT_NOTHING, NOTHING, NOTHING))
        path = git_path(target.workspace_id, "commitToGit")
        return gate.Draft(
            does=does,
            changes=tuple(rows),
            requests=(gate.WriteRequest("POST", path, body),),
            postconditions={
                "committed": [change.key for change in chosen],
                "remote_before": status.remote_commit,
            },
            revision=revision(link, status),
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        sleep = self.sleep or writes.real_sleep
        unmet = wait_operation(read, sent, sleep)
        if unmet:
            return unmet
        status = status_after(plan.target, read, sleep)
        if status is None:
            return [UNMET_STATUS]
        before = str(plan.draft.postconditions.get("remote_before") or "")
        if status.remote_commit == before:
            unmet.append(UNMET_MOVED.format(head=short(before)))
        committed = _keys(plan.draft.postconditions.get("committed"))
        unmet += [
            UNMET_COMMITTED.format(name=change.label)
            for change in status.changes
            if change.workspace_change and change.key in committed
        ]
        return unmet


# -- update -------------------------------------------------------------------


@dataclass
class GitUpdate:
    """Update the target workspace from the head of its branch. For items in
    conflict, `allow_override` names the policy `PreferRemote` and
    `keep_workspace` the policy `PreferWorkspace`: one of them, never both."""

    allow_override: bool = False
    keep_workspace: bool = False
    sleep: Sleep | None = field(default=None, compare=False)

    operation: ClassVar[str] = OPERATION_UPDATE

    @property
    def params(self) -> dict[str, Any]:
        return {
            "allow_override": self.allow_override,
            "keep_workspace": self.keep_workspace,
        }

    @property
    def policy(self) -> str:
        if self.allow_override:
            return POLICY
        return POLICY_KEEP if self.keep_workspace else ""

    def _policy_row(self, conflicts: Sequence[GitChange]) -> str:
        if self.allow_override:
            if not conflicts:
                return OVERRIDE_NONE
            return OVERRIDE.format(count=len(conflicts), names=_names(conflicts))
        if not conflicts:
            return KEEP_NONE
        return KEEP.format(count=len(conflicts), names=_names(conflicts))

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        if self.allow_override and self.keep_workspace:
            raise _refuse(REFUSED_FLAGS, BOTH_POLICIES)
        where = _where(target)
        link, status = read_git(target, read)
        conflicts = [change for change in status.changes if change.in_conflict]
        if conflicts and not self.policy:
            raise _refuse(
                REFUSED_CONFLICT,
                _conflict(conflicts, where) + CONFLICT_UPDATE.format(where=where),
            )
        incoming = [change for change in status.changes if change.remote_change]
        local = [
            change
            for change in status.changes
            if change.workspace_change and not change.remote_change
        ]
        warnings: list[str] = []
        if self.policy:
            warnings.append(self._policy_row(conflicts))
        if local:
            warnings.append(LOCAL_ONLY.format(count=len(local), names=_names(local)))
        rows = [
            gate.Change(
                change.label,
                CONFLICT_BEFORE.format(
                    remote=change.remote_change, local=change.workspace_change
                ),
                CONFLICT_KEPT if self.keep_workspace else CONFLICT_AFTER,
            )
            if change.in_conflict
            else gate.Change(
                change.label,
                UPDATE_BEFORE.format(change=change.remote_change),
                UPDATE_AFTER.get(change.remote_change, UPDATE_AFTER_DEFAULT),
            )
            for change in incoming
        ]
        rows.append(
            gate.Change(
                WHAT_HEAD, short(status.workspace_head), short(status.remote_commit)
            )
        )
        body: dict[str, Any] = {
            "remoteCommitHash": status.remote_commit,
            "workspaceHead": status.workspace_head,
            # "Update From Git": "When incoming items are present and the allow
            # override items is not specified or is provided as false, the
            # update operation will not start." The plan lists each incoming
            # item, and the confirm is the consent.
            "options": {"allowOverrideItems": True},
        }
        if self.policy:
            body["conflictResolution"] = {
                "conflictResolutionType": "Workspace",
                "conflictResolutionPolicy": self.policy,
            }
        path = git_path(target.workspace_id, "updateFromGit")
        return gate.Draft(
            does=UPDATE_DOES.format(
                where=where,
                repository=link.repository,
                branch=link.branch,
                folder=link.folder,
                head=short(status.remote_commit),
            ),
            changes=tuple(rows),
            requests=(gate.WriteRequest("POST", path, body),),
            postconditions={
                "workspace_head": status.remote_commit,
                "updated": [change.key for change in incoming],
            },
            revision=revision(link, status),
            warnings=tuple(warnings),
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        sleep = self.sleep or writes.real_sleep
        unmet = wait_operation(read, sent, sleep)
        if unmet:
            return unmet
        status = status_after(plan.target, read, sleep)
        if status is None:
            return [UNMET_STATUS]
        want = str(plan.draft.postconditions.get("workspace_head") or "")
        if status.workspace_head != want:
            unmet.append(
                UNMET_HEAD.format(want=short(want), got=short(status.workspace_head))
            )
        updated = _keys(plan.draft.postconditions.get("updated"))
        unmet += [
            UNMET_UPDATED.format(name=change.label)
            for change in status.changes
            if change.remote_change and change.key in updated
        ]
        return unmet
