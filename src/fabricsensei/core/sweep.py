"""External ingestion — inferred activity rows and usage aggregates (ADR §6).

An `fs` row is written by the command that did the thing. Everything else that
happens to an estate — a Desktop publish by someone else, a refresh triggered
in the portal, an owner change — leaves only metadata behind. This module turns
that metadata into `external` rows, which render as `⚠ inferred`.

**No live calls happen here.** The port is defined and the inference is pure;
the backend that implements `EstateSweep` is `fabric.estate.RestSweep`, and
`resolve_sweeper()` returns it. Run history is its one dated source: the
ended runs of every model and of every run item become `refresh` rows
(`core.activity`).

Usage views are separate on purpose. They come from the Power BI Activity
Events admin API, which a non-admin principal frequently cannot call. That is a
normal outcome: the sweep still completes, the views value is simply absent,
and the command still prints its table (ADR §6, partial data).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from fabricsensei.core.activity import (
    ACTION_PERMISSION,
    ACTION_PUBLISH,
    ACTION_VIEWS,
    ACTIONS,
    SOURCE_EXTERNAL,
    ActivityError,
    Event,
)
from fabricsensei.core.state import StateMigrationError, state

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fabricsensei.core.profiles import Profile

#: The default usage window. Rendered as part of the value (`34 views / 7d`),
#: never assumed by the reader.
DEFAULT_WINDOW_DAYS = 7

#: What the usage source did, per sweep. One boolean cannot say the difference
#: between "no workspace answered" and "three of four answered", and the two
#: have different exit codes (ADR §4).
USAGE_AVAILABLE = "available"
USAGE_PARTIAL = "partial"
USAGE_UNAVAILABLE = "unavailable"
USAGE_NOT_REQUESTED = "not_requested"


#: `SweepResult.cause` when the client has no session: the name of the error
#: the read layer raises (`fabric.client.AuthRequiredError`), as
#: `describe_failure` writes it. `core` does not import the read layer.
CAUSE_SIGN_IN = "AuthRequiredError"


class UsageUnavailableError(RuntimeError):
    """The usage source could not be read — commonly a non-admin principal."""


def describe_failure(exc: BaseException) -> str:
    """Name a backend failure without quoting it.

    A backend's exception text is remote prose: it can carry a request URL with
    a SAS `sig=` in it, a token fragment, or a whole response body, and this
    string lands in a note, on stderr and in `--json`. Only the class name and
    a status code survive — the same discipline `SignInError` applies to MSAL.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    return f"{name}, status {status}" if isinstance(status, int) else name


@dataclass(frozen=True)
class ItemMetadata:
    """What a metadata read says about one item. Every field may be unknown."""

    workspace_id: str
    item_id: str
    name: str | None = None
    modified_utc: datetime | None = None
    modified_by: str | None = None
    action: str = ACTION_PUBLISH


@dataclass(frozen=True)
class UsageAggregate:
    """Report views for one item, as an aggregate. Never per-user events."""

    workspace_id: str
    item_id: str
    count: int
    name: str | None = None
    window: str = f"{DEFAULT_WINDOW_DAYS}d"
    observed_utc: datetime | None = None


class EstateSweep(Protocol):
    """The read surface a sweep needs. Implemented by the REST client."""

    def items(self, *, tenant_id: str, workspace_id: str) -> Sequence[ItemMetadata]:
        """Item metadata for one workspace."""

    def usage(
        self, *, tenant_id: str, workspace_id: str, window_days: int
    ) -> Sequence[UsageAggregate]:
        """Usage aggregates. Raises `UsageUnavailableError` when unreadable."""


#: Why a sweep stopped before its last workspace. Stable strings: `--json`.
STOP_BUDGET = "budget"
STOP_THROTTLED = "throttled"


@dataclass(frozen=True)
class RefreshSweep:
    """What the refresh read of one workspace returned.

    The rows travel with the stop signal. A read that stops in the middle of a
    workspace already spent its calls, so the rows it has are kept and written.
    """

    events: tuple[Event, ...] = ()
    #: Models in the workspace, and how many of their histories did not read.
    models: int = 0
    unread: int = 0
    #: The first failed call in short form: method, endpoint, one fixed cause.
    cause: str = ""
    #: Run items in the workspace, how many of their job histories did not
    #: read, and the first failed call of those. Their rows are in `events`.
    run_items: int = 0
    runs_unread: int = 0
    runs_cause: str = ""
    #: The calls a run item pass left in the budget when it stopped for them.
    keep: int = 0
    #: `STOP_BUDGET` or `STOP_THROTTLED` when the sweep must not go on.
    stop: str = ""
    #: The wait the tenant named on a throttle, in seconds, when it named one.
    wait: float | None = None


def resolve_sweeper() -> EstateSweep | None:
    """The configured sweep backend: the REST sweeper.

    Imported here, not at the top: `core` holds the port and the read layer
    holds the backend. Tests replace this function.
    """
    from fabricsensei.fabric.estate import RestSweep

    return RestSweep()


@dataclass(frozen=True)
class SweepResult:
    """What one sweep produced, and what it could not answer.

    Three states, not one boolean, because "some workspaces answered" and "none
    answered" are different answers: the first is degradation the caller can
    read around, the second is a question that went unanswered.
    """

    events: tuple[Event, ...] = ()
    #: `available` · `partial` · `unavailable` · `not_requested`.
    usage_status: str = USAGE_AVAILABLE
    notes: tuple[str, ...] = ()
    #: Workspaces whose metadata was read.
    workspaces: tuple[str, ...] = ()
    #: Workspaces that gave nothing: the metadata did not read, or no history
    #: did (no model's refresh history and no run item's job history).
    failed_workspaces: tuple[str, ...] = ()
    #: How many workspaces the sweep was asked to read.
    asked: int = 0
    #: Why the first failed workspace gave nothing, in short form.
    cause: str = ""
    #: Workspaces whose usage aggregates could not be read.
    usage_failures: tuple[str, ...] = ()
    #: `STOP_BUDGET` or `STOP_THROTTLED` when the sweep stopped before the last
    #: workspace. Empty for a sweep that asked every workspace.
    stopped: str = ""
    #: Rows the journal did not hold before this sweep, and rows the secret
    #: guard refused. Set by the caller that writes them; `events` is what was
    #: read, new or not.
    written: int = 0
    refused: int = 0

    @property
    def budget_spent(self) -> bool:
        return self.stopped == STOP_BUDGET

    @property
    def throttled(self) -> bool:
        return self.stopped == STOP_THROTTLED

    @property
    def usage_events(self) -> tuple[Event, ...]:
        return tuple(e for e in self.events if e.action == ACTION_VIEWS)

    @property
    def usage_available(self) -> bool:
        """Whether the usage column can be trusted as complete."""
        return self.usage_status in (USAGE_AVAILABLE, USAGE_NOT_REQUESTED)

    @property
    def usage_partial(self) -> bool:
        return self.usage_status == USAGE_PARTIAL

    @property
    def metadata_answered(self) -> bool:
        """Whether any workspace answered at all.

        A sweep where every workspace failed produced nothing. Reporting that
        as a clean run would answer a question nobody could answer.
        """
        # A sweep that stopped inside its first workspace still answered when
        # that workspace gave rows.
        if self.workspaces or self.events:
            return True
        return not (self.failed_workspaces or self.stopped)


def infer_events(
    metadata: Sequence[ItemMetadata],
    *,
    profile: str,
    tenant_id: str,
) -> list[Event]:
    """Turn item metadata into `external` rows.

    An item with no `modified_utc` produces **no row**. An event with no
    timestamp is not an event: it would land under "now", which would claim a
    publish happened at sweep time.
    """
    events: list[Event] = []
    for item in metadata:
        if item.modified_utc is None:
            continue
        if item.action not in ACTIONS:
            raise ActivityError(
                f"unknown action {item.action!r} from the sweep source"
            )
        events.append(
            Event(
                profile=profile,
                tenant_id=tenant_id,
                workspace_id=item.workspace_id,
                action=item.action,
                source=SOURCE_EXTERNAL,
                when=item.modified_utc,
                model=item.name,
                item_id=item.item_id or "",
                who=item.modified_by,
                detail={"basis": "modifiedDate"}
                if item.action != ACTION_PERMISSION
                else {"basis": "configuredBy"},
            )
        )
    return events


def window_anchor(moment: datetime) -> datetime:
    """The stable timestamp a windowed aggregate is keyed on.

    A usage aggregate is not an event: it is one number for a window, and the
    same window read twice is the same fact. Keying it on sweep time makes
    every sweep a new row, so two sweeps a second apart double the estate's
    view counts. The anchor is the start of the UTC day the window was read
    in — the finest bucket a `Nd` window is meaningful at.
    """
    return moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def usage_events(
    aggregates: Sequence[UsageAggregate],
    *,
    profile: str,
    tenant_id: str,
    observed: datetime | None = None,
) -> tuple[list[Event], list[str]]:
    """Turn usage aggregates into `views` rows, plus notes for refused rows.

    `detail` is the stored `{count, window}` pair (ADR §6). `34 views / 7d` is
    a rendering of that pair, never the stored form.

    An aggregate with neither an `observed_utc` nor a window has nothing to key
    on — stamping it "now" would multiply it across sweeps — so it is refused
    with a note rather than stored under a timestamp we invented.
    """
    anchor = window_anchor(observed or datetime.now(UTC))
    events: list[Event] = []
    notes: list[str] = []
    for aggregate in aggregates:
        window = (aggregate.window or "").strip()
        if aggregate.observed_utc is None and not window:
            notes.append(
                f"{aggregate.workspace_id}: usage row for "
                f"{aggregate.item_id or 'an unnamed item'} names neither an "
                "observation time nor a window — not stored"
            )
            continue
        events.append(
            Event(
                profile=profile,
                tenant_id=tenant_id,
                workspace_id=aggregate.workspace_id,
                action=ACTION_VIEWS,
                source=SOURCE_EXTERNAL,
                when=aggregate.observed_utc or anchor,
                model=aggregate.name,
                item_id=aggregate.item_id or "",
                detail={"count": int(aggregate.count), "window": window},
            )
        )
    return events, notes


@dataclass
class _Collector:
    events: list[Event] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def sweep_profile(
    *,
    profile: str,
    tenant_id: str,
    workspace_ids: Sequence[str],
    sweeper: EstateSweep,
    window_days: int = DEFAULT_WINDOW_DAYS,
    include_usage: bool = True,
    account: Profile | None = None,
    label: Callable[[str], str] | None = None,
) -> SweepResult:
    """Read metadata for every workspace and return the rows it implies.

    A workspace that cannot be read is a note, not an exception: one
    unreadable workspace must not hide the four that answered. Which
    workspaces answered is tracked per workspace, so the caller can tell a
    partial answer from no answer at all.

    A backend with a `refreshes` read returns a `RefreshSweep`: the ended
    refresh runs of a workspace as rows. It needs `account`, the profile whose
    tenant it reads. A spent call budget or a throttle stops the sweep with one
    note: the rows already read are kept, and no other workspace is asked. A
    workspace where no history read counts as failed, never as swept.

    A backend with a `runs` read is asked in a second pass, after every
    workspace gave its models: the ended runs of the run items (`core.runs`)
    of each workspace, as rows in the same shape. So no model of any workspace
    loses a call to a run item.

    `label` names a workspace in a note. Without it a note starts with the id,
    for a caller that puts the name in itself.
    """
    name = label or str
    cause = ""
    collected = _Collector()
    swept: list[str] = []
    failed: list[str] = []
    usage_ok: list[str] = []
    usage_failed: list[str] = []
    stopped = ""
    read_refreshes = getattr(sweeper, "refreshes", None) if account else None
    read_runs = getattr(sweeper, "runs", None) if account else None
    #: The workspaces whose first pass ended, and what it returned.
    read: dict[str, RefreshSweep] = {}
    done = 0

    for workspace_id in workspace_ids:
        try:
            metadata = sweeper.items(tenant_id=tenant_id, workspace_id=workspace_id)
            refreshes = (
                read_refreshes(account=account, workspace_id=workspace_id)
                if read_refreshes is not None
                else RefreshSweep()
            )
        except Exception as exc:  # noqa: BLE001 - backends fail in many ways
            failed.append(workspace_id)
            cause = cause or describe_failure(exc)
            collected.notes.append(
                f"{name(workspace_id)}: metadata unreadable "
                f"({describe_failure(exc)})"
            )
            continue
        collected.events.extend(
            infer_events(metadata, profile=profile, tenant_id=tenant_id)
        )
        collected.events.extend(refreshes.events)
        if refreshes.unread:
            collected.notes.append(
                f"{name(workspace_id)}: refresh history unavailable for "
                f"{refreshes.unread} of {refreshes.models} model(s) — "
                f"{refreshes.cause or 'unreadable'}"
            )
        if refreshes.stop:
            stopped = refreshes.stop
            collected.notes.append(
                _stop_note(refreshes, done=done, total=len(workspace_ids))
            )
            break
        read[workspace_id] = refreshes
        done += not (refreshes.models and refreshes.unread == refreshes.models)

    # The second pass: the run items, after every model of every workspace.
    #: The workspaces whose run item pass did not end: the one the pass
    #: stopped in, and each one after it. Their models were read, but they
    #: are not swept, as a workspace the first pass stopped in is not.
    held: tuple[str, ...] = ()
    if read_runs is not None and not stopped:
        for count, workspace_id in enumerate(read):
            runs = read_runs(account=account, workspace_id=workspace_id)
            collected.events.extend(runs.events)
            read[workspace_id] = replace(
                read[workspace_id],
                run_items=runs.run_items,
                runs_unread=runs.runs_unread,
                runs_cause=runs.runs_cause,
            )
            if runs.runs_unread:
                collected.notes.append(
                    f"{name(workspace_id)}: run history unavailable for "
                    f"{runs.runs_unread} of {runs.run_items} run item(s) — "
                    f"{runs.runs_cause or 'unreadable'}"
                )
            if runs.stop:
                stopped = runs.stop
                collected.notes.append(
                    _runs_stop_note(runs, done=count, total=len(read))
                )
                held = tuple(read)[count:]
                break

    # A workspace gave nothing when no history in it read: no model's and no
    # run item's.
    for workspace_id, got in read.items():
        if workspace_id in held:
            continue
        asked = got.models + got.run_items
        if asked and got.unread + got.runs_unread == asked:
            failed.append(workspace_id)
            cause = cause or got.cause or got.runs_cause or "unreadable"
        else:
            swept.append(workspace_id)
    failed.sort(key=list(workspace_ids).index)

    for workspace_id in swept if include_usage else ():
        try:
            aggregates = sweeper.usage(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                window_days=window_days,
            )
        except UsageUnavailableError as exc:
            usage_failed.append(workspace_id)
            collected.notes.append(
                f"{name(workspace_id)}: usage unavailable "
                f"({describe_failure(exc)})"
            )
            continue
        except Exception as exc:  # noqa: BLE001 - backends fail in many ways
            usage_failed.append(workspace_id)
            collected.notes.append(
                f"{name(workspace_id)}: usage unreadable "
                f"({describe_failure(exc)})"
            )
            continue
        usage_ok.append(workspace_id)
        rows, refused = usage_events(
            aggregates, profile=profile, tenant_id=tenant_id
        )
        collected.events.extend(rows)
        collected.notes.extend(refused)

    return SweepResult(
        events=tuple(collected.events),
        usage_status=_usage_status(
            include_usage=include_usage,
            answered=usage_ok,
            failed=usage_failed,
            metadata_failed=bool(failed) and not swept,
        ),
        notes=tuple(collected.notes),
        workspaces=tuple(swept),
        failed_workspaces=tuple(failed),
        usage_failures=tuple(usage_failed),
        stopped=stopped,
        asked=len(workspace_ids),
        cause=cause,
    )


def _runs_stop_note(runs: RefreshSweep, *, done: int, total: int) -> str:
    """The one note of a sweep that stopped in its run item pass."""
    if runs.stop == STOP_THROTTLED:
        return _stop_note(runs, done=done, total=total)
    return (
        f"run items not read in {total - done} of {total} workspace(s) — the "
        f"budget keeps {runs.keep} calls: the reserve, and one more read of "
        "the models. Run it again later."
    )


def _stop_note(refreshes: RefreshSweep, *, done: int, total: int) -> str:
    """The one note of a sweep that stopped before its last workspace."""
    if refreshes.stop == STOP_THROTTLED:
        wait = (
            f" It asked for {int(refreshes.wait)}s."
            if refreshes.wait is not None
            else ""
        )
        return (
            f"the tenant throttled the sweep — stopped after {done} of {total} "
            f"workspace(s).{wait} Run it again later."
        )
    return (
        f"call budget spent — sweep stopped after {done} of {total} "
        "workspace(s). Run it again later."
    )


def _usage_status(
    *,
    include_usage: bool,
    answered: Sequence[str],
    failed: Sequence[str],
    metadata_failed: bool,
) -> str:
    """The three-state usage outcome.

    A caller that passed `include_usage=False` did not ask, and "did not ask"
    is not "unavailable". A sweep where no workspace could be read never
    reached the usage source at all, which is unavailable, not available.
    """
    if not include_usage:
        return USAGE_NOT_REQUESTED
    if metadata_failed:
        return USAGE_UNAVAILABLE
    if not failed:
        return USAGE_AVAILABLE
    return USAGE_PARTIAL if answered else USAGE_UNAVAILABLE


# -- resume (#184) --------------------------------------------------------
#
# A client whose sweep needs more calls than one hour's budget is read over
# several runs: each run starts where the last one stopped, and goes on to the
# last workspace. A run that reaches the last workspace is the end of a full
# pass, and the next run starts at the first again. The point is kept in the
# state file (`sweep_resume`), for one set of workspaces: a sweep of another
# set starts at the first.


def linked_ids(profile: Profile) -> list[str]:
    """The workspaces a sweep of the whole client reads, sorted. A workspace
    linked under two names is one workspace, read once, and an id is one id
    in any letter case."""
    return sorted(
        {
            workspace_id.casefold(): workspace_id
            for workspace_id in sorted(profile.workspace_map.values(), reverse=True)
        }.values()
    )


def _digest(workspace_ids: Sequence[str]) -> str:
    """One value for a set of workspace ids, in any order and letter case."""
    joined = "\n".join(sorted({workspace.casefold() for workspace in workspace_ids}))
    return hashlib.sha256(joined.encode()).hexdigest()


def resume_order(profile: str, workspace_ids: Sequence[str]) -> list[str]:
    """The workspaces this sweep reads, in order: from the workspace the last
    sweep of the same set stopped at, to the last one. Every workspace when
    no point is kept, the set changed, or the state file cannot be read."""
    ids = list(workspace_ids)
    try:
        with state() as connection:
            row = connection.execute(
                "SELECT workspaces, next_workspace FROM sweep_resume WHERE profile = ?",
                (profile,),
            ).fetchone()
    except (sqlite3.Error, OSError, StateMigrationError):
        return ids
    if row is None or row["workspaces"] != _digest(ids):
        return ids
    folded = [workspace.casefold() for workspace in ids]
    start = str(row["next_workspace"]).casefold()
    return ids[folded.index(start) :] if start in folded else ids


def keep_resume(
    profile: str,
    workspace_ids: Sequence[str],
    order: Sequence[str],
    result: SweepResult,
) -> None:
    """Keep where the next sweep starts: the first workspace of `order` that
    this sweep did not reach, when it stopped for the budget or a throttle.
    A sweep that did not stop read to the last workspace: the point goes.

    A state file that cannot be written loses the point, never the sweep:
    the next sweep then starts at the first workspace.
    """
    reached = {
        workspace.casefold()
        for workspace in (*result.workspaces, *result.failed_workspaces)
    }
    left = [w for w in order if w.casefold() not in reached] if result.stopped else []
    try:
        with state() as connection:
            if left:
                connection.execute(
                    "INSERT OR REPLACE INTO sweep_resume "
                    "(profile, workspaces, next_workspace, saved_utc) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        profile,
                        _digest(workspace_ids),
                        left[0],
                        datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    ),
                )
            else:
                connection.execute(
                    "DELETE FROM sweep_resume WHERE profile = ?", (profile,)
                )
            connection.commit()
    except (sqlite3.Error, OSError, StateMigrationError):
        return


def resume_note(
    workspace_ids: Sequence[str], order: Sequence[str], label: Callable[[str], str]
) -> str | None:
    """The note of a sweep that started where the last one stopped."""
    if len(order) == len(workspace_ids) or not order:
        return None
    return (
        f"resumed at {label(order[0])}, where the last sweep stopped — "
        f"{len(order)} of {len(workspace_ids)} workspace(s) left in this pass."
    )
