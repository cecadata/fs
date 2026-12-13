"""The write gate: every write to a tenant goes through here (#145).

ADR 0001 §7 and ADR 0004 §5. No write has its own rules, and no write path
skips a step. The steps, in order:

1. **Write opt-in** (`Profile.writes_allowed_tenant`). Checked first, before
   the profile flag and the workspace switch. The client opts in with
   `fs clients edit <client> --allow-writes <tenant-id>`, for the tenant it
   is on: a profile moved to another tenant takes no write.
2. **Profile flag** `read_only`: the master off.
3. **Workspace switch** (`Profile.writes`): every workspace starts read-only.
4. **Plan**: before → after, read from the tenant by the write type. The
   digest binds the whole plan: target, stage, operation, parameters,
   revision, changes, every request and the postconditions.
5. **Confirm**: the typed workspace name (and `prod` for a `prod` workspace),
   or a plan hash: one run, ten minutes, bound to the digest.
6. **Plan again**: the profile is read again from `profiles.yml`, steps 1 to
   3 run again, and the write type plans again. A digest that changed is
   drift: nothing is sent.
7. **Send**: per request, an `intent` journal row, then the send step: its
   budget call, its token renewal, the request built and checked, then the
   profile read from disk again (and a stage deploy's stages read again)
   right before the request goes out.
8. **Verify**: the write type reads the tenant back.
9. **Journal**: each row ends `done` or `failed`, and keeps the old value.

A write type is one module in `core/writes/`: `operation`, `params`,
`plan(target, read) -> Draft` and `verify(plan, read, sent) -> unmet`. It
declares its requests and never sends one: `execute` hands each to the send
step, which `cli/gate.py` binds to `fabricsensei.fabric.send`.

`core/` reads no tenant itself: `read` and `send` are passed in.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from fabricsensei.core import state
from fabricsensei.core.profiles import STAGE_PROD, Profile, ProfileError, ProfileStore

#: A fictional tenant id: the offline tests write to it, so no test spells a
#: real one.
PLACEHOLDER_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

#: How long a plan hash is good for (ADR 0001 §7).
PLAN_HASH_TTL = timedelta(minutes=10)

#: Why the gate refused, as `unanswered` names it. In the order of the checks.
REFUSED_TENANT = "tenant"
REFUSED_READ_ONLY = "read-only"
REFUSED_WORKSPACE = "workspace"
REFUSED_SWITCH = "writes-off"
REFUSED_SESSION = "session"
REFUSED_HASH = "plan-hash"
REFUSED_CONFIRM = "confirm"
REFUSED_DRIFT = "drift"
REFUSED_BODY = "body"
#: The token, or the profile's account, is for another user than the plan's
#: (#155). Every plan acts as one account, and its digest binds it.
REFUSED_ACCOUNT = "account"
ACCOUNT_CHANGED = (
    "the profile's Microsoft account changed after the plan — nothing was "
    "sent. Plan again."
)
#: A read of a write would take the call budget below its reserve.
REFUSED_BUDGET = "budget"
#: The unmet line of a verify whose reads stopped at the budget's reserve.
BUDGET_SPENT = "budget spent before the verify could read the tenant back"
#: A workspace a write reads in is not linked to its client (#151).
NOT_LINKED = "{profile} links no workspace named {workspace!r} — nothing was sent."
#: An access change (#156) that declares more than one request.
REFUSED_REQUESTS = "requests"
ONE_ACCESS_REQUEST = "an access change sends exactly one request — nothing was sent."

#: The journal states of one request. A request that reached the tenant
#: stays `sent` or `done`. `unsent` is a step after a failed one.
INTENT = "intent"
SENT = "sent"
DONE = "done"
FAILED = "failed"
UNSENT = "unsent"

#: The `detail` of a `failed` row whose request reached the tenant: it gave
#: an answer. Any other `failed` row stopped before an answer (a budget, a
#: token, a check of the send step, or a transport that failed).
ANSWERED = "the tenant answered status {status} to step {step}"

#: The longest tenant error a line, a journal row or `--json` holds.
TENANT_ERROR_MAX = 200


def tenant_error_of(body: Any) -> str:
    """The error code and message of a refused send, as one short line, or
    `""`. Power BI: `error.code`, `error["pbi.error"].code`, `error.message`.
    Fabric: `errorCode`, `message`. Tenant text: redacted (`core.redact`),
    one line, cut to `TENANT_ERROR_MAX` characters."""
    from fabricsensei.core.redact import redact_text

    if not isinstance(body, Mapping):
        return ""
    error = body.get("error")
    codes: list[str] = []
    message: Any = ""
    if isinstance(error, Mapping):
        codes.append(str(error.get("code") or ""))
        pbi = error.get("pbi.error")
        if isinstance(pbi, Mapping):
            codes.append(str(pbi.get("code") or ""))
        message = error.get("message") or ""
    else:
        codes.append(str(body.get("errorCode") or ""))
        message = body.get("message") or ""
    seen: list[str] = []
    for code in codes:
        if code and code not in seen:
            seen.append(code)
    head = " / ".join(seen)
    text = f"{head}: {message}" if head and message else head or str(message)
    text = redact_text(" ".join(str(text).split()))
    if len(text) > TENANT_ERROR_MAX:
        text = text[: TENANT_ERROR_MAX - 1] + "…"
    return text


#: The `detail` of a `failed` row whose send a stop (Ctrl-C) cut: nobody
#: knows whether the request reached the tenant, so it is taken as one that
#: did.
INTERRUPTED = (
    "stopped at the send of step {step}: the tenant may have taken it — "
    "check the workspace before you send it again"
)


def interrupted(status: str, detail: str | None) -> bool:
    """Whether a stop (Ctrl-C) cut the send of a journal row."""
    return status == FAILED and str(detail or "").startswith(
        INTERRUPTED.split("{", 1)[0]
    )


#: How far back a write that a stop cut is named before the next write.
INTERRUPTED_WINDOW = timedelta(days=7)


def interrupted_steps(profile: str, workspace_id: str) -> list[str]:
    """When each write to this workspace that a stop cut at its send began,
    in the last `INTERRUPTED_WINDOW`: the next write names them first. A
    journal that cannot be read names none."""
    since = (datetime.now(UTC) - INTERRUPTED_WINDOW).isoformat()
    try:
        with state.state() as db:
            rows = db.execute(
                "SELECT started_utc, status, detail FROM write_journal "
                "WHERE profile = ? AND workspace_id = ? AND status = ? "
                "AND started_utc >= ? ORDER BY id",
                (profile, workspace_id, FAILED, since),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [
        str(row["started_utc"])[:16]
        for row in rows
        if interrupted(row["status"], row["detail"])
    ]


def reached_tenant(status: str, detail: str | None) -> bool:
    """Whether a journal row's request reached the tenant: `sent` and `done`
    did, and a `failed` row did when the tenant answered it, or when a stop
    cut its send (unknown: taken as reached)."""
    if status in (SENT, DONE):
        return True
    text = str(detail or "")
    return status == FAILED and text.startswith(
        (ANSWERED.split("{", 1)[0], INTERRUPTED.split("{", 1)[0])
    )

#: The hard bounds of `poll`, whatever a write type passes. A running item
#: is read every 60 s (ADR 0004 §6), so no poll reads faster than its caller
#: asks and none waits longer than that between two reads.
POLL_MAX_ATTEMPTS = 120
POLL_MAX_INTERVAL = 60.0

#: A GET of one tenant path, as JSON. Passed in: `core/` reads no tenant.
Reader = Callable[[str], Any]


class GateRefused(Exception):
    """The gate said no. Exit 2, and nothing was sent.

    `retry_after` is the wait in seconds a throttled read (`429`) named. A
    verify that polls waits for it and reads again, in place of ending.
    `status` is the HTTP status of a read that failed, when the tenant gave
    one: a write type tells a `404` (gone) from any other failure."""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        retry_after: float | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.retry_after = retry_after
        self.status = status


@dataclass(frozen=True)
class Target:
    """One linked workspace of one profile. `workspace` is the linked name."""

    profile: Profile
    workspace: str

    @property
    def workspace_id(self) -> str:
        return self.profile.workspace_map.get(self.workspace, "")

    @property
    def stage(self) -> str:
        return self.profile.stage_of(self.workspace)


@dataclass(frozen=True)
class Change:
    """One value the write changes: what it is, before, after."""

    what: str
    before: Any
    after: Any


@dataclass(frozen=True)
class WriteRequest:
    """One request a write sends. Declared by a write type, sent only by the
    send step. `path` is relative to the tenant API, and must lie under
    `/workspaces/<the target's workspace id>/`. The one exception is the
    deploy of a pipeline stage (#153): `/deploymentPipelines/<id>/deploy`,
    for the pipeline and the target stage the gate bound (`PipelineBinding`).

    A write type passes the body as a mapping, or as JSON bytes. Either is
    frozen here, at plan time, into canonical JSON bytes (sorted keys): the
    digest covers those bytes, and the send step sends those bytes. No
    mutable mapping reaches the send. Bytes that are not JSON are refused
    (`BadBody`), and the gate turns that into exit 2 before any confirm.
    """

    method: str
    path: str
    body: bytes | Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.body is None:
            return
        value: Any = self.body
        if isinstance(value, (bytes, bytearray)):
            try:
                value = json.loads(bytes(value))
            except ValueError:
                raise BadBody("a request body is not valid JSON") from None
        frozen = json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
        object.__setattr__(self, "body", frozen)


class BadBody(ValueError):
    """A request body that is not JSON. Refused at plan time."""


@dataclass(frozen=True)
class Connection:
    """A tenant connection for one checked target: the GET reader, and the
    send step bound to that target's workspace and tenant (`transmit`: no
    attribute in `src` is named after a write verb).

    `transmit(request, ready)`: `execute` passes `ready`, the gate's last
    checks (the profile from disk, a stage deploy's stages). The send step
    calls it after its own steps (the budget, the token renewal) and right
    before the request leaves, so no step of its own runs after them
    (`cli/gate.py` `connect`). `ready` is required, with no default: a call
    site cannot leave the last checks out."""

    read: Reader
    transmit: Callable[[WriteRequest, Callable[[], None]], Sent]


@dataclass(frozen=True)
class Sent:
    """What the send step keeps of an answer: the status, the two headers a
    long-running operation names, `body`: the parsed JSON of a 2xx answer
    with a JSON content type, up to `SENT_BODY_MAX` bytes, else `None` (a write
    that ends in the call, a `200`, gives its result there), and its
    `Retry-After` in whole seconds, capped at `POLL_MAX_INTERVAL` (the first
    status read waits for it). No other header. `sent_utc` is when the
    request left, on the local clock (`None` when the send step did not say):
    the cancel of a run item reads it (`core/writes/cancel.py`)."""

    status: int
    location: str | None = None
    operation_id: str | None = None
    body: Any = None
    retry_after: int | None = None
    sent_utc: datetime | None = field(default=None, compare=False)
    tenant_error: str = field(default="", compare=False)


#: The largest answer body the send step keeps, in bytes.
SENT_BODY_MAX = 64 * 1024


@dataclass(frozen=True)
class Draft:
    """What a write type's `plan` returns.

    `does` is one plain line for the plan print and the Radar pane (#146).
    `requests` run in order, one journal row each. `postconditions` are what
    `verify` will check. `revision` is a snapshot of the target's state (an
    etag, a last change time). `warnings` are plain lines the plan shows with
    a `⚠`, like the refresh limit of a Pro workspace (#76). `reaches` names
    who the change reaches besides the target, for a v0.7 write that changes
    who or when (the lock of #154): one plain line, pinned under `does`. A
    write with none leaves it `""`, and the digest and `--json` stay as they
    were for it. It is one line: a line break is refused.

    `journal` holds old values the local journal keeps besides the changes,
    and nothing else shows: not the plan print, not `--json` (#155 keeps the
    full old owner there, the plan shows a handle). The digest binds it.

    `next_step` is a command the done line offers, like `fs refresh run`
    after a parameter change (#150): a hint for the person, never run by `fs`.
    """

    does: str
    changes: tuple[Change, ...]
    requests: tuple[WriteRequest, ...]
    postconditions: Mapping[str, Any] = field(default_factory=dict)
    revision: str = ""
    warnings: tuple[str, ...] = ()
    reaches: str = ""
    journal: Mapping[str, Any] = field(default_factory=dict)
    next_step: str = ""

    def __post_init__(self) -> None:
        if not self.requests:
            raise ValueError("a write sends one request or more")
        if "\n" in self.reaches or "\r" in self.reaches:
            raise ValueError("a reaches line is one line")


class WriteType(Protocol):
    """A write. One small module each in `core/writes/`."""

    #: A name for the journal and the plan, like `model.refresh`.
    operation: str
    #: Every parameter of this write. Part of the plan digest.
    params: Mapping[str, Any]

    def plan(self, target: Target, read: Reader) -> Draft:
        """Read the tenant, and say what changes and which requests do it."""
        ...

    def verify(
        self, plan: Plan, read: Reader, sent: tuple[Sent, ...]
    ) -> Sequence[str]:
        """Read the tenant back. Return each postcondition that is not true:
        an empty list is a verified write. `poll` waits a bounded time."""
        ...


@runtime_checkable
class ReadsElsewhere(Protocol):
    """A write type that reads in other linked workspaces of its own client
    (#151, a rebind reads the model it points to). `reads_in` holds their
    linked names. The reader may GET there; the send stays bound to the
    target. It is part of `params`, so the digest binds it."""

    reads_in: tuple[str, ...]


def reads_in(write: WriteType) -> tuple[str, ...]:
    """The linked names a write type reads in besides its target: none for
    a write type that names none."""
    if isinstance(write, ReadsElsewhere):
        return tuple(str(name) for name in write.reads_in)
    return ()


def linked_ids(target: Target, names: Sequence[str]) -> tuple[str, ...]:
    """The ids of `names` in the target's own profile, in order. A name the
    client does not link is refused: a write reads in no workspace of another
    client, and so of no other tenant. The digest binds these ids, so a
    relink between the plan and the send is drift."""
    linked = target.profile.workspace_map
    ids = []
    for name in names:
        if not linked.get(name):
            raise GateRefused(
                REFUSED_WORKSPACE,
                NOT_LINKED.format(profile=target.profile.name, workspace=name),
            )
        ids.append(linked[name])
    return tuple(ids)


def _account(profile: Profile) -> str:
    """The profile's Microsoft account as the token check matches it."""
    return (profile.microsoft_account or "").strip().casefold()


@runtime_checkable
class SpendsCalls(Protocol):
    """A write type that names the most calls the rest of its run spends
    (#78: a schedule change reads the schedules of other items). The gate
    checks the budget has them above its reserve at each connect: before the
    first plan, and again before the plan of the send. A write type may
    lower it once its plan has read the tenant: the second stage then counts
    what the plan read, not the most any plan could read."""

    calls: int


@runtime_checkable
class Notes(Protocol):
    """A write type whose verify passed with a plain note: what it took as
    the postcondition, when the tenant says it in other words (a run item
    Fabric stopped on a cancel reads `Completed`). The gate keeps the note in
    the journal row, and the done line prints it."""

    verified_note: str


def note_of(write: WriteType) -> str:
    """The note of a verified write, or `""`: one line, as every line."""
    if isinstance(write, Notes):
        return " ".join(str(write.verified_note or "").split())
    return ""


def calls_of(write: WriteType) -> int:
    """The calls a write type names, or 0 for one that names none."""
    if isinstance(write, SpendsCalls):
        return max(int(write.calls), 0)
    return 0


# -- the one write outside a workspace path: a pipeline deploy (#153) --------

#: A deployment pipeline id or a stage id: a UUID, nothing else. Each goes
#: into a path.
_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

#: Why a pipeline deploy was refused before its plan.
NO_STAGE = "the pipeline has no stage {stage} — nothing was sent."
STAGE_ELSEWHERE = (
    "the target stage is not on {profile}/{workspace} — its workspace is "
    "another one, so nothing was sent."
)
STAGES_CUT = (
    "the stage list of the pipeline was cut after its first page — nothing was sent."
)
BAD_PIPELINE = "a pipeline id or a stage id is not a UUID — nothing was sent."
NOT_BEFORE = (
    "the source stage is not the stage just before the target in this "
    "pipeline — nothing was sent."
)
SOURCE_UNLINKED = (
    "the source stage is on a workspace {profile} does not link — "
    "nothing was sent."
)

#: Why a pipeline deploy was refused: a stage that is not where it must be.
REFUSED_STAGE = "stage"


@dataclass(frozen=True)
class PipelineBinding:
    """The one deployment pipeline, the one source stage and the one target
    stage a write may deploy. Its paths lie under `/deploymentPipelines/<id>/`,
    not under a workspace: the gate binds the target stage to the target's
    workspace and the source stage to the stage just before it, on a
    workspace the same client links (`bind_pipeline`). The send step takes
    exactly one POST, `/deploymentPipelines/<pipeline_id>/deploy`, whose
    `sourceStageId` and `targetStageId` are these two (`fabric/send.py`)."""

    pipeline_id: str
    source_stage_id: str
    target_stage_id: str


@dataclass(frozen=True)
class BoundStages:
    """What `bind_pipeline` read: the workspace id of each stage, and the
    linked name of the source stage's workspace (only read, never written)."""

    target_workspace_id: str
    source_workspace_id: str
    source_workspace: str

    def digest_part(self, binding: PipelineBinding) -> tuple[str, ...]:
        return (
            binding.pipeline_id,
            binding.source_stage_id,
            self.source_workspace_id,
            binding.target_stage_id,
            self.target_workspace_id,
        )


def pipeline_of(write: WriteType) -> PipelineBinding | None:
    """The pipeline binding of the stage deploy write type (#153), and of no
    other: an object that only looks like it gets none, so the send step
    refuses its pipeline path. `None` for every other write."""
    from fabricsensei.core.writes import stage_deploy

    if type(write) is not stage_deploy.StageDeploy:
        return None
    if write.operation != stage_deploy.OPERATION:
        return None
    return PipelineBinding(
        str(write.pipeline_id), str(write.source_stage_id), str(write.target_stage_id)
    )


# -- the one access change of a workspace role (#156) -------------------------


@dataclass(frozen=True)
class AccessBinding:
    """The one role assignment change a write may send (#156): its verb, the
    principal and the role of an add, the assignment id and the role of a
    role change, the assignment id of a removal. Every field is a parameter
    of the write, so the digest binds it. The send step takes exactly one
    request of this shape, under `/workspaces/<the target>/roleAssignments`,
    and refuses any other request on a role assignment path, and any PATCH
    (`fabric/send.py`)."""

    method: str
    principal_id: str
    principal_type: str
    role: str
    assignment_id: str


def access_of(write: WriteType) -> AccessBinding | None:
    """The access binding of the access write type (#156), and of no other:
    an object that only looks like it gets none, so the send step refuses
    its role assignment path. `None` for every other write."""
    from fabricsensei.core.writes import access

    if type(write) is not access.AccessChange:
        return None
    method = access.METHODS.get(write.action)
    if method is None or write.operation != access.OPERATIONS[write.action]:
        return None
    return AccessBinding(
        method=method,
        principal_id=str(write.principal_id),
        principal_type=str(write.principal_type),
        role=str(write.role),
        assignment_id=str(write.assignment_id),
    )


def stages_path(pipeline_id: str) -> str:
    """The Fabric path of the stage list of one deployment pipeline."""
    return f"/deploymentPipelines/{pipeline_id}/stages"


#: A stage list that names one stage id twice proves nothing: which row is
#: the stage is a guess (#249, Codex round 2).
STAGE_TWICE = "the stage list names one stage twice — nothing was sent."


def _listed_twice(rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a stage id appears in more than one row, case-folded."""
    ids = [str(row.get("id") or "").casefold() for row in rows]
    named = [one for one in ids if one]
    return len(named) != len(set(named))


def _order(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("order"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return -1


def bind_pipeline(
    binding: PipelineBinding, target: Target, read: Reader
) -> BoundStages:
    """Read the stages of the bound pipeline. The target stage must exist and
    sit on the target's workspace. The source stage must be the stage just
    before it, on a workspace the same client links (a read, so its write
    switch may stay off). Run at each plan, again right before the send
    (`execute`), and the target stage once more after the deploy ended
    (`target_stage_workspace`). Fabric takes stage ids, not workspace ids,
    and the tenant cannot make the check and the send one step: see the
    residual window above `STAGE_REASSIGNED`."""
    ids = (binding.pipeline_id, binding.source_stage_id, binding.target_stage_id)
    if not all(_UUID.fullmatch(value) for value in ids):
        raise GateRefused(REFUSED_WORKSPACE, BAD_PIPELINE)
    listing = read(stages_path(binding.pipeline_id))
    if isinstance(listing, Mapping) and (
        listing.get("continuationToken") or listing.get("continuationUri")
    ):
        raise GateRefused(REFUSED_WORKSPACE, STAGES_CUT)
    rows = listing.get("value") if isinstance(listing, Mapping) else None
    stages = sorted(
        (row for row in rows or [] if isinstance(row, Mapping)), key=_order
    )
    if _listed_twice(stages):
        raise GateRefused(REFUSED_STAGE, STAGE_TWICE)
    index = next(
        (
            at
            for at, row in enumerate(stages)
            if str(row.get("id") or "").lower() == binding.target_stage_id.lower()
        ),
        None,
    )
    if index is None:
        raise GateRefused(
            REFUSED_WORKSPACE, NO_STAGE.format(stage=binding.target_stage_id)
        )
    stage = stages[index]
    workspace_id = str(stage.get("workspaceId") or "")
    if not workspace_id or workspace_id.lower() != target.workspace_id.lower():
        raise GateRefused(
            REFUSED_WORKSPACE,
            STAGE_ELSEWHERE.format(
                profile=target.profile.name, workspace=target.workspace
            ),
        )
    source = stages[index - 1] if index else None
    if (
        source is None
        or _order(source) != _order(stage) - 1
        or str(source.get("id") or "").lower() != binding.source_stage_id.lower()
    ):
        raise GateRefused(REFUSED_STAGE, NOT_BEFORE)
    source_workspace_id = str(source.get("workspaceId") or "")
    linked = {
        value.lower(): name for name, value in target.profile.workspace_map.items()
    }
    source_name = (
        linked.get(source_workspace_id.lower()) if source_workspace_id else None
    )
    if source_name is None:
        raise GateRefused(
            REFUSED_WORKSPACE, SOURCE_UNLINKED.format(profile=target.profile.name)
        )
    return BoundStages(workspace_id, source_workspace_id, source_name)


# The residual window of a pipeline deploy (the v0.7 audit, F1). Fabric
# takes stage ids, and no call binds a stage to a workspace in the deploy
# itself, so the check and the send cannot be one step. `execute` narrows
# the window and detects what is left of it:
#
# 1. Inside the send step, after its budget call and its token renewal and
#    right before the POST, one GET of the stage list (keeping the budget's
#    reserve, with the token's tenant and user checked): a target stage
#    that is not on the bound workspace any more sends nothing.
# 2. After the deploy ended (the verify waited on its operation), one GET
#    again: a target stage on another workspace now is exit 2, a loud line
#    and a journal row (`STAGE_REASSIGNED`).
#
# What stays open: a stage reassigned after the GET before the POST and
# before Fabric resolves the stage to a workspace, then put back before the
# GET after the deploy. fs sees neither; the tenant's own audit log does.

#: Why a deploy ends in exit 2 after it reached the tenant: the target stage
#: is on another workspace (or gone) after the deploy, could not be read
#: back (a failed read, a cut list, an answer of another shape), or the
#: budget's reserve stopped the read.
STAGE_REASSIGNED = (
    "the target stage was reassigned during the deploy — check "
    "{profile}/{workspace} and the workspace the stage is on now"
)
STAGE_UNREAD = (
    "the target stage could not be read back after the deploy — check "
    "{profile}/{workspace} and the stage's workspace in the pipeline"
)
STAGE_BUDGET = (
    "budget spent before the target stage could be read back after the "
    "deploy — check {profile}/{workspace} and the stage's workspace in the "
    "pipeline"
)


def target_stage_workspace(binding: PipelineBinding, read: Reader) -> str | None:
    """The workspace id the target stage sits on now, lower case: `""` when
    the full list names no such stage (it was deleted) or the stage has no
    workspace. `None` when the answer proves nothing: a cut list, a body
    that is not a list of stages that each name an id, or one stage id in
    two rows."""
    listing = read(stages_path(binding.pipeline_id))
    if not isinstance(listing, Mapping) or (
        listing.get("continuationToken") or listing.get("continuationUri")
    ):
        return None
    rows = listing.get("value")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        stage_id = row.get("id")
        if not isinstance(stage_id, str) or not stage_id.strip():
            return None
    if _listed_twice(rows):
        return None  # a stage listed twice: no row is the stage for sure
    for row in rows:
        if str(row["id"]).casefold() == binding.target_stage_id.casefold():
            return str(row.get("workspaceId") or "").lower()
    return ""


def _stage_after(binding: PipelineBinding, plan: Plan, read: Reader) -> str:
    """The line of a target stage that is not on the target after the
    deploy, or `""` when it still is. A read or an answer that proves
    nothing gets its own line, and the write ends in exit 2 as well: no
    error of this read leaves `execute` unjournalled."""
    target = plan.target
    words = {"profile": target.profile.name, "workspace": target.workspace}
    try:
        now = target_stage_workspace(binding, read)
    except GateRefused as exc:
        if exc.reason == REFUSED_BUDGET:
            return STAGE_BUDGET.format(**words)
        return STAGE_UNREAD.format(**words)
    except Exception:  # noqa: BLE001 - any failure is no proof, and exit 2
        return STAGE_UNREAD.format(**words)
    if now is None:
        return STAGE_UNREAD.format(**words)
    if now == target.workspace_id.lower():
        return ""
    return STAGE_REASSIGNED.format(**words)


@dataclass(frozen=True)
class Plan:
    """A checked target and its draft, with the digest that binds them.
    `pipeline` is what the gate bound of a stage deploy (#153): the pipeline,
    the stages and the workspace id of each. Empty for any other write."""

    operation: str
    target: Target
    params: Mapping[str, Any]
    draft: Draft
    digest: str
    pipeline: tuple[str, ...] = ()

    @property
    def changes(self) -> tuple[Change, ...]:
        return self.draft.changes

    @property
    def noop(self) -> bool:
        """The target is already in the planned state: nothing to send."""
        return all(change.before == change.after for change in self.changes)

    def old_value(self) -> dict[str, Any]:
        return {change.what: change.before for change in self.changes}

    def new_value(self) -> dict[str, Any]:
        return {change.what: change.after for change in self.changes}


@dataclass(frozen=True)
class Confirmation:
    """Proof that this plan was confirmed: typed, or by its plan hash."""

    digest: str
    plan_hash: str | None = None


@dataclass(frozen=True)
class Outcome:
    """The end of one write. `journal_ids` holds one row per request sent or
    tried. `unmet` names the postconditions verify did not see."""

    status: str
    journal_ids: tuple[int, ...]
    detail: str = ""
    unmet: tuple[str, ...] = field(default_factory=tuple)
    #: The error code and message the tenant answered a refused step with
    #: (`tenant_error_of`), or `""`.
    tenant_error: str = ""


def _now() -> datetime:
    return datetime.now(UTC)


def poll[T](
    probe: Callable[[], T | None],
    *,
    attempts: int,
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
    backoff: float = 1.0,
    max_interval: float | None = None,
) -> T | None:
    """For a verify that waits: ask `probe` up to `attempts` times, with
    `sleep(interval)` between. The first answer that is not `None` wins.
    `None` means the time is up. Tests pass their own `sleep`.

    With `backoff` above 1 each wait is the one before times `backoff`, up
    to `max_interval`: a long operation is read less often the longer it
    runs, so it spends fewer calls of the budget (`poll_waits`).

    The bounds are hard, whatever a write type asks: at most
    `POLL_MAX_ATTEMPTS` attempts and `POLL_MAX_INTERVAL` seconds between two.
    """
    if attempts < 1:
        raise ValueError("poll needs one attempt or more")
    waits = poll_waits(
        min(attempts, POLL_MAX_ATTEMPTS),
        interval,
        backoff=backoff,
        max_interval=max_interval,
    )
    for wait in waits:
        answer = probe()
        if answer is not None:
            return answer
        if wait is not None:
            sleep(wait)
    return None


def poll_waits(
    attempts: int,
    interval: float,
    *,
    backoff: float = 1.0,
    max_interval: float | None = None,
) -> list[float | None]:
    """The wait after each of `attempts` reads (`None` after the last), in
    the hard bounds of `poll`."""
    cap = min(interval if max_interval is None else max_interval, POLL_MAX_INTERVAL)
    wait = min(max(interval, 0.0), POLL_MAX_INTERVAL)
    waits: list[float | None] = []
    for attempt in range(attempts):
        if attempt + 1 >= attempts:
            waits.append(None)
            break
        waits.append(wait)
        wait = min(max(wait * max(backoff, 1.0), wait), max(cap, wait))
    return waits


def attempts_within(
    seconds: float,
    interval: float,
    *,
    backoff: float = 1.0,
    max_interval: float | None = None,
) -> int:
    """How many reads a poll makes to wait `seconds` in all, on this clock:
    the first read, and one after each wait until the waits reach `seconds`.
    At most `POLL_MAX_ATTEMPTS`."""
    reads, waited = 1, 0.0
    waits = poll_waits(
        POLL_MAX_ATTEMPTS, interval, backoff=backoff, max_interval=max_interval
    )
    for wait in waits:
        if waited >= seconds or wait is None:
            break
        waited += wait
        reads += 1
    return reads


#: The refusal of step 1: the client did not opt in to writes, or opted in
#: for another tenant than the one it is on.
NOT_ALLOWED = (
    "{profile}: writes are not allowed for this client — a person allows "
    "them with `fs clients edit {profile} --allow-writes <tenant-id>`."
)


def check_tenant(profile: Profile) -> None:
    """Steps 1 and 2: the write opt-in, then the profile flag. A write command
    runs them before it reads the tenant to find its target, so a client that
    did not opt in is not read at all."""
    if not profile.writes_allowed:
        raise GateRefused(REFUSED_TENANT, NOT_ALLOWED.format(profile=profile.name))
    if profile.read_only:
        raise GateRefused(
            REFUSED_READ_ONLY,
            f"{profile.name} is read-only — writes are refused before planning.",
        )


def check(target: Target) -> None:
    """Steps 1 to 3. The write opt-in is first: a client without it is
    refused whatever the flag and the switch say."""
    profile = target.profile
    check_tenant(profile)
    if not target.workspace_id:
        raise GateRefused(
            REFUSED_WORKSPACE,
            f"{profile.name} links no workspace named {target.workspace!r}.",
        )
    if not profile.writes_on(target.workspace):
        raise GateRefused(
            REFUSED_SWITCH,
            f"writes are off for {profile.name}/{target.workspace} — "
            f"`fs clients edit {profile.name} --writes-on {target.workspace}` "
            "switches them on.",
        )


def _body_text(request: WriteRequest) -> str | None:
    """The frozen body bytes, as the digest reads them."""
    body = request.body
    return body.decode() if isinstance(body, bytes) else None


def _digest(
    operation: str,
    target: Target,
    params: Mapping[str, Any],
    draft: Draft,
    reads: Sequence[str] = (),
    pipeline: Sequence[str] = (),
) -> str:
    """What a plan hash binds: the whole plan (ADR 0001 §7), so the hash of
    one plan can never run another. `reads` is the write type's `reads_in`,
    resolved to the workspace ids the reader may GET in: the gate binds them
    here, sorted, whatever the write type puts in `params`, so a relink of a
    name is drift. The Microsoft account is bound too (#155): a profile
    edited to another user between the plan and the send is drift.
    `pipeline` is the pipeline id, the source and the target stage ids and
    the workspace id the gate read for each (#153): a write with none adds
    no key."""
    bound: dict[str, Any] = {
        "reads_in": sorted(reads),
        "profile": target.profile.name,
        "account": _account(target.profile),
        "tenant_id": target.profile.tenant_id,
        "workspace": target.workspace,
        "workspace_id": target.workspace_id,
        "stage": target.stage,
        "operation": operation,
        "params": dict(params),
        "revision": draft.revision,
        "does": draft.does,
        "warnings": list(draft.warnings),
        "changes": [[c.what, c.before, c.after] for c in draft.changes],
        "requests": [[r.method, r.path, _body_text(r)] for r in draft.requests],
        "postconditions": dict(draft.postconditions),
    }
    if pipeline:
        bound["pipeline"] = list(pipeline)
    if draft.reaches:
        bound["reaches"] = draft.reaches
    if draft.journal:
        bound["journal"] = dict(draft.journal)
    text = json.dumps(bound, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def make_plan(write: WriteType, target: Target, read: Reader) -> Plan:
    """Steps 1 to 4. Nothing is read before the checks pass. A pipeline
    deploy (#153) has its target stage bound to the target first."""
    check(target)
    reads = linked_ids(target, reads_in(write))
    binding = pipeline_of(write)
    pipeline: tuple[str, ...] = ()
    if binding is not None:
        pipeline = bind_pipeline(binding, target, read).digest_part(binding)
    try:
        draft = write.plan(target, read)
    except BadBody:
        raise GateRefused(
            REFUSED_BODY, "a request body is not valid JSON — nothing was sent."
        ) from None
    if access_of(write) is not None and len(draft.requests) != 1:
        raise GateRefused(REFUSED_REQUESTS, ONE_ACCESS_REQUEST)
    return Plan(
        operation=write.operation,
        target=target,
        params=dict(write.params),
        draft=draft,
        digest=_digest(
            write.operation, target, write.params, draft, reads, pipeline
        ),
        pipeline=pipeline,
    )


def confirm_words(plan: Plan) -> tuple[str, ...]:
    """The words a person types: the workspace name, then `prod` for a
    `prod` workspace. A workspace with no stage is `prod`."""
    words = (plan.target.workspace,)
    return (*words, STAGE_PROD) if plan.target.stage == STAGE_PROD else words


def confirm_typed(plan: Plan, answers: Sequence[str]) -> Confirmation:
    """Step 5 on a terminal: every word typed as asked, nothing else."""
    if tuple(answer.strip() for answer in answers) != confirm_words(plan):
        raise GateRefused(
            REFUSED_CONFIRM, "the confirm did not match — nothing was sent."
        )
    return Confirmation(digest=plan.digest)


def issue_hash(plan: Plan, *, now: datetime | None = None) -> str:
    """Step 5 with no terminal: a new hash for this plan, good for one run
    and ten minutes. Hashes past their ten minutes are dropped here."""
    moment = now or _now()
    issued = moment.isoformat()
    seed = f"{plan.digest}|{issued}|{os.urandom(8).hex()}"
    plan_hash = hashlib.sha256(seed.encode()).hexdigest()[:16]
    with state.state() as db:
        db.execute(
            "DELETE FROM plan_hashes WHERE issued_utc < ?",
            ((moment - PLAN_HASH_TTL).isoformat(),),
        )
        db.execute(
            "INSERT INTO plan_hashes (hash, digest, issued_utc) VALUES (?, ?, ?)",
            (plan_hash, plan.digest, issued),
        )
        db.commit()
    return plan_hash


def redeem_hash(
    plan: Plan, plan_hash: str, *, now: datetime | None = None
) -> Confirmation:
    """Step 5 for an agent: the hash must be known, bound to this very plan,
    unused, and between zero and ten minutes old. Redeeming it uses it up."""
    moment = now or _now()
    given = plan_hash.strip()
    with state.state() as db:
        row = db.execute(
            "SELECT digest, issued_utc, used_utc FROM plan_hashes WHERE hash = ?",
            (given,),
        ).fetchone()
        age = (
            moment - datetime.fromisoformat(row["issued_utc"]) if row else timedelta()
        )
        if row is None:
            reason = "no plan has this hash"
        elif row["used_utc"]:
            reason = "this plan hash was used"
        elif row["digest"] != plan.digest:
            reason = "the plan changed since this hash was printed"
        elif age < timedelta() or age > PLAN_HASH_TTL:
            # A clock that went back is no proof of a fresh hash.
            reason = "this plan hash expired after 10 minutes"
        else:
            used = db.execute(
                "UPDATE plan_hashes SET used_utc = ? "
                "WHERE hash = ? AND used_utc IS NULL",
                (moment.isoformat(), given),
            )
            db.commit()
            reason = "" if used.rowcount == 1 else "this plan hash was used"
    if reason:
        raise GateRefused(REFUSED_HASH, f"{reason} — plan again.")
    return Confirmation(digest=plan.digest, plan_hash=given)


def _reload(name: str) -> Profile:
    """The profile as `profiles.yml` holds it now."""
    try:
        return ProfileStore.load().get(name)
    except ProfileError:
        raise GateRefused(
            REFUSED_DRIFT, f"{name} could not be read again — nothing was sent."
        ) from None


#: Why a send or a definition read stopped: the profile on disk is not the
#: one the second plan checked (the v0.7 audit, F2).
PROFILE_CHANGED = (
    "{profile} changed in profiles.yml after the plan — nothing was sent. "
    "Plan again."
)


def _safety(target: Target) -> tuple[Any, ...]:
    """Every field of a profile the gate's checks and digest stand on: the
    tenant and its write opt-in, `read_only`, the write switch and the stage
    of the target, every linked id (the target, a `reads_in` workspace, the
    source stage of a pipeline) and the account."""
    profile = target.profile
    return (
        profile.tenant_id.strip().lower(),
        # Defence in depth: step 1 refuses a changed opt-in first today.
        profile.writes_allowed_tenant.strip().lower(),
        profile.read_only,
        profile.writes_on(target.workspace),
        target.stage,
        target.workspace_id,
        tuple(sorted(profile.workspace_map.items())),
        _account(profile),
    )


def recheck_profile(
    target: Target, reload: Callable[[str], Profile] = _reload
) -> None:
    """Read the profile from disk again, right before a send or a definition
    read, and refuse when one safety field is not what the plan checked:
    another process may edit `profiles.yml` while the second plan reads the
    tenant. Steps 1 to 3 run on what is read too."""
    now = Target(reload(target.profile.name), target.workspace)
    check(now)
    if _safety(now) != _safety(target):
        raise GateRefused(
            REFUSED_DRIFT, PROFILE_CHANGED.format(profile=target.profile.name)
        )


#: Why a send was refused after a step before it reached the tenant.
STOPPED = (
    "the gate refused step {step} ({reason}) after the steps before it "
    "reached the tenant"
)
#: The journal detail of a first step the last checks refused.
REFUSED_LAST = "the gate refused step {step} ({reason}) — nothing was sent"
#: Why a deploy was refused right before its POST: the stages the gate read
#: again are not the ones the second plan bound.
STAGE_MOVED = (
    "the pipeline's stages changed after the plan — nothing was sent. "
    "Plan again."
)


def _ready_to_send(
    plan: Plan,
    binding: PipelineBinding | None,
    read: Reader,
    reload: Callable[[str], Profile],
) -> None:
    """The checks right before one request goes out, run by the send step
    after its own steps (`Connection`). A stage deploy reads its stages
    again first (one GET: the reader keeps the budget's reserve and checks
    the token), then the profile is read from disk again: the last check
    before the send is the one with no tenant call."""
    if binding is not None:
        bound = bind_pipeline(binding, plan.target, read).digest_part(binding)
        if bound != plan.pipeline:
            raise GateRefused(REFUSED_DRIFT, STAGE_MOVED)
    recheck_profile(plan.target, reload)


def _stopped(
    plan: Plan,
    confirmation: Confirmation,
    step: int,
    row: int,
    sent_rows: Sequence[int],
    detail: str,
) -> Outcome:
    """Step `step` failed: its row `failed`, each step after it `unsent`."""
    _journal_end([row], FAILED, detail)
    rows = [*sent_rows, row]
    for later, rest in enumerate(plan.draft.requests[step:], start=step + 1):
        rows.append(_journal_start(plan, confirmation, later, rest, status=UNSENT))
    return Outcome(FAILED, tuple(rows), detail)


def _journal_start(
    plan: Plan,
    confirmation: Confirmation,
    step: int,
    request: WriteRequest,
    status: str = INTENT,
) -> int:
    target = plan.target
    with state.state() as db:
        cursor = db.execute(
            "INSERT INTO write_journal (started_utc, profile, tenant_id, "
            "workspace_id, operation, plan_hash, step, steps, method, path, "
            "old_value, new_value, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _now().isoformat(),
                target.profile.name,
                target.profile.tenant_id,
                target.workspace_id,
                plan.operation,
                confirmation.plan_hash,
                step,
                len(plan.draft.requests),
                request.method,
                request.path,
                json.dumps(
                    {**plan.old_value(), **plan.draft.journal},
                    sort_keys=True,
                    default=str,
                ),
                json.dumps(plan.new_value(), sort_keys=True, default=str),
                status,
            ),
        )
        db.commit()
        return int(cursor.lastrowid or 0)


#: The profile fields that decide whether and where a write lands (#145).
#: A change to one is a row of the write journal, as a write is: the write
#: opt-in, the read-only flag, the write switches, the stages and the deploy
#: envs. Each has its own operation. The rows reach no tenant: the method
#: says the config changed, and the path names the profile's field.
CONFIG_OPERATIONS: dict[str, str] = {
    "writes_allowed_tenant": "client.writes-allowed",
    "read_only": "client.read-only",
    "writes": "client.writes",
    "stage": "client.stage",
    "deploy": "client.deploy",
    # Where each linked name points: a write lands on the id (Codex round 2,
    # F4). A relink drops the switch, the stage and the deploy envs of it.
    "workspace_map": "client.workspace-map",
}
CONFIG_METHOD = "CONFIG"
CONFIG_PATH = "profiles.yml:{profile}.{field}"
#: The `detail` of a config row whose save failed.
CONFIG_NOT_SAVED = "profiles.yml was not saved — nothing was changed"


class JournalUnavailable(Exception):
    """The write journal could not be written: a config change that needs a
    row is refused before the profile is saved."""


class JournalNotClosed(Exception):
    """The profile was saved, and its journal rows could not be marked
    `done`: they stay `intent`."""


def config_values(profile: Profile) -> dict[str, Any]:
    """The journalled fields of a profile, as stored: raw, so a padded id
    made plain is a change too."""
    values = {
        "writes_allowed_tenant": profile.writes_allowed_tenant,
        "read_only": profile.read_only,
        "writes": profile.writes,
        "stage": profile.stage,
        "deploy": profile.deploy,
        "workspace_map": profile.workspace_map,
    }
    return {name: copy.deepcopy(values[name]) for name in CONFIG_OPERATIONS}


def _config_detail(name: str, after: Any) -> str:
    """The `detail` of a `done` config row: what the field says now."""
    if name == "writes_allowed_tenant":
        return "writes allowed" if after else "writes not allowed"
    if name == "read_only":
        return "read-only on" if after else "read-only off"
    return f"{name} changed"


def save_config(store: ProfileStore, profile: Profile) -> list[int]:
    """Save `profiles.yml`, with a row of the write journal for each
    journalled field of `profile` that the save changes.

    One transaction under the lock of `profiles.yml` (`ProfileStore.commit`):
    the file is read again, and the old value of each field is the one the
    file holds now, not a stale copy. A profile another command changed
    since this one read it is refused (`ProfileConflict`), nothing saved.
    The rows are written first, as `intent`, then the file, then the rows
    are `done`. A journal that cannot be written raises `JournalUnavailable`
    and saves nothing. A save that fails marks the rows `failed` and raises
    again. A profile that is new to the file has no old value: no row.
    Returns the ids of the rows."""
    rows: list[int] = []
    changed: list[str] = []
    now: dict[str, Any] = {}
    try:
        with store.commit() as (disk, merged):
            fresh = disk.profiles.get(profile.name)
            saved = merged.profiles.get(profile.name)
            if fresh is not None and saved is not None:
                before = config_values(fresh)
                now = config_values(saved)
                changed = [n for n in CONFIG_OPERATIONS if before[n] != now[n]]
                rows = _config_intents(
                    profile, changed, before, now, old_tenant=fresh.tenant_id
                )
    except JournalUnavailable:
        raise
    except Exception:
        # The save's own error is the one to report: a journal that fails
        # here too leaves the rows `intent`.
        if rows:
            with contextlib.suppress(sqlite3.Error, OSError):
                _journal_end(rows, FAILED, CONFIG_NOT_SAVED)
        raise
    if not rows:
        return []
    try:
        with state.state() as db:
            db.executemany(
                "UPDATE write_journal SET status = ?, detail = ?, "
                "finished_utc = ? WHERE id = ?",
                [
                    (DONE, _config_detail(name, now[name]), _now().isoformat(), row)
                    for row, name in zip(rows, changed, strict=True)
                ],
            )
            db.commit()
    except (sqlite3.Error, OSError) as exc:
        raise JournalNotClosed(type(exc).__name__) from None
    return rows


def _config_intents(
    profile: Profile,
    changed: Sequence[str],
    before: Mapping[str, Any],
    now: Mapping[str, Any],
    old_tenant: str = "",
) -> list[int]:
    """One `intent` row for each changed field, in one transaction. A state
    file that cannot take them raises `JournalUnavailable`. The row carries
    the tenant the old value was for: an overwrite to another tenant leaves
    the old tenant's opt-in under the old tenant."""
    if not changed:
        return []
    moment = _now().isoformat()
    try:
        with state.state() as db:
            rows = [
                int(
                    db.execute(
                        "INSERT INTO write_journal (started_utc, profile, "
                        "tenant_id, workspace_id, operation, plan_hash, step, "
                        "steps, method, path, old_value, new_value, status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            moment,
                            profile.name,
                            old_tenant or profile.tenant_id,
                            "",
                            CONFIG_OPERATIONS[name],
                            None,
                            step,
                            len(changed),
                            CONFIG_METHOD,
                            CONFIG_PATH.format(profile=profile.name, field=name),
                            json.dumps({name: before[name]}, sort_keys=True),
                            json.dumps({name: now[name]}, sort_keys=True),
                            INTENT,
                        ),
                    ).lastrowid
                    or 0
                )
                for step, name in enumerate(changed, start=1)
            ]
            db.commit()
    except (sqlite3.Error, OSError) as exc:
        raise JournalUnavailable(type(exc).__name__) from None
    return rows


def _journal_end(journal_ids: Sequence[int], status: str, detail: str) -> None:
    with state.state() as db:
        db.executemany(
            "UPDATE write_journal SET status = ?, detail = ?, finished_utc = ? "
            "WHERE id = ?",
            [(status, detail, _now().isoformat(), row) for row in journal_ids],
        )
        db.commit()


def execute(
    plan: Plan,
    confirmation: Confirmation,
    *,
    write: WriteType,
    connect: Callable[[Target], Connection],
    reload: Callable[[str], Profile] = _reload,
    journal: list[int] | None = None,
) -> Outcome:
    """Steps 6 to 9. `journal` gets the ids of the rows this run wrote: a
    caller reads its own rows by id, never "the rows after the last one", so
    a run in another window is never taken for this one.

    The profile is read again from `profiles.yml`: a switch turned off, a
    relink or `read_only: true` from another process while a person typed
    stops the write here. `connect` opens the connection again from that
    profile, with its tenant check. Then the write type plans again, and a
    digest that is not the confirmed one is drift (ADR 0001 §7). The requests
    sent are the ones of this fresh plan: the plan that was checked.

    Inside the send step, after its budget call and its token renewal and
    right before each request, the profile is read from disk once more
    (`recheck_profile`, through `ready`): a switch turned off during the
    second plan, the journal row, the budget or the renewal sends nothing.
    A stage deploy also reads its stages again there, before the POST, and
    its target stage after the deploy ended (the residual window above
    `STAGE_REASSIGNED`).

    Journal: a request that reached the tenant stays `sent`, then `done` when
    the verify saw the change. The step that failed is `failed`, and each
    step after it is `unsent`. A verify that fails leaves the sent rows
    `sent`, with the reason in `detail`.
    """
    if confirmation.digest != plan.digest:
        raise GateRefused(REFUSED_CONFIRM, "the confirm is for another plan.")
    target = Target(reload(plan.target.profile.name), plan.target.workspace)
    check(target)
    if _account(target.profile) != _account(plan.target.profile):
        # Before `connect`: no token of another user is opened.
        raise GateRefused(REFUSED_ACCOUNT, ACCOUNT_CHANGED)
    connection = connect(target)
    fresh = make_plan(write, target, connection.read)
    if fresh.digest != plan.digest:
        raise GateRefused(
            REFUSED_DRIFT,
            "the target changed after the plan — nothing was sent. Plan again.",
        )
    requests = fresh.draft.requests
    binding = pipeline_of(write)
    sent_rows: list[int] = []
    sent: list[Sent] = []
    for step, request in enumerate(requests, start=1):
        row = _journal_start(fresh, confirmation, step, request)
        refused: list[GateRefused] = []

        def ready(refused: list[GateRefused] = refused) -> None:
            """The stages and the profile once more: the send step calls
            this after its budget call and its token renewal, right before
            the request leaves."""
            try:
                _ready_to_send(fresh, binding, connection.read, reload)
            except GateRefused as exc:
                refused.append(exc)
                raise

        try:
            answer = connection.transmit(request, ready)
        except KeyboardInterrupt:
            # The request may have left: its row says so (taken as reached),
            # each step after it is `unsent`, and the stop goes on.
            cut = _stopped(
                fresh, confirmation, step, row, sent_rows,
                INTERRUPTED.format(step=step),
            )  # fmt: skip
            if journal is not None:
                journal.extend(cut.journal_ids)
            raise
        except Exception as exc:  # noqa: BLE001 - any failure is journalled
            if refused:
                no = refused[0]
                if not sent_rows:
                    # Nothing reached the tenant: the row ends `failed`, the
                    # rest `unsent`, and the refusal is exit 2.
                    detail = REFUSED_LAST.format(step=step, reason=no.reason)
                    _stopped(fresh, confirmation, step, row, sent_rows, detail)
                    raise no from None
                detail = STOPPED.format(step=step, reason=no.reason)
            else:
                detail = f"the send of step {step} failed ({type(exc).__name__})"
        else:
            if 200 <= answer.status < 300:
                _journal_end([row], SENT, "")
                sent_rows.append(row)
                sent.append(answer)
                continue
            detail = ANSWERED.format(status=answer.status, step=step)
            if answer.tenant_error:
                detail += f": {answer.tenant_error}"
            stopped = _stopped(fresh, confirmation, step, row, sent_rows, detail)
            return dataclasses.replace(stopped, tenant_error=answer.tenant_error)
        return _stopped(fresh, confirmation, step, row, sent_rows, detail)
    failure = ""
    unmet: tuple[str, ...] = ()
    try:
        unmet = tuple(write.verify(fresh, connection.read, tuple(sent)))
    except Exception as exc:  # noqa: BLE001 - an unread verify is a failure
        if not (isinstance(exc, GateRefused) and exc.reason == REFUSED_BUDGET):
            failure = f"the verify could not read the tenant ({type(exc).__name__})"
        else:
            # A read that would go below the budget's reserve ends the
            # verify: an unmet line, and no send after it.
            unmet = (BUDGET_SPENT,)
    # A deploy reads its target stage once more, after the deploy ended: a
    # stage reassigned during it is the loud line, whatever the verify saw.
    moved = _stage_after(binding, fresh, connection.read) if binding else ""
    if moved:
        # The stage line first, and what the verify said after it.
        detail = moved
        if failure:
            detail += f" · {failure}"
        elif unmet:
            detail += " · the verify did not see: " + ", ".join(unmet)
        _journal_end(sent_rows, SENT, detail)
        return Outcome(FAILED, tuple(sent_rows), detail, (moved, *unmet))
    if failure:
        _journal_end(sent_rows, SENT, failure)
        return Outcome(FAILED, tuple(sent_rows), failure)
    if unmet:
        detail = "the verify did not see: " + ", ".join(unmet)
        _journal_end(sent_rows, SENT, detail)
        return Outcome(FAILED, tuple(sent_rows), detail, unmet)
    note = note_of(write)
    _journal_end(sent_rows, DONE, note)
    return Outcome(DONE, tuple(sent_rows), note)
