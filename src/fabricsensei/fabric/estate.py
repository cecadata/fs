"""Estate reads — the REST client wired into the commands that need it.

`fabric/client.py` is transport: GETs, retries, budget, cache. This module is
the layer above it that the CLI actually calls, and it does three things the
transport deliberately does not.

**It turns rows into domain objects.** `core.inventory` owns what a row means;
this module hands it the rows and hands the result back, so no command ever
reads a raw `displayName` out of a dict.

**It degrades instead of failing.** Ownership comes from a second endpoint that
a non-admin principal frequently cannot call. A workspace whose items read but
whose owners did not is a workspace with an owner column of `⚠ unknown`, not a
failed command (ADR §6).

**It is the one seam tests replace.** `open_client` is the single place a
`FabricClient` is constructed for a profile, so a recorded transport replaces
every estate read at once and no default test run can reach a tenant.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fabricsensei.core import activity, checks
from fabricsensei.core.auth import AuthResult, Workspace
from fabricsensei.core.board import is_model
from fabricsensei.core.inventory import (
    ItemInfo,
    WorkspaceInfo,
    parse_items,
    parse_owners,
    parse_report_models,
    parse_workspaces,
)
from fabricsensei.core.profiles import Profile
from fabricsensei.core.refresh import RefreshRun, parse_refresh_history
from fabricsensei.core.runs import is_run_item, job_type, parse_job_instances
from fabricsensei.core.sweep import (
    STOP_BUDGET,
    STOP_THROTTLED,
    RefreshSweep,
    UsageUnavailableError,
)
from fabricsensei.fabric.client import (
    FabricClient,
    NotCachedError,
    RateBudgetExceededError,
    Read,
    RestError,
    ThrottledError,
    call_of,
)

#: Owner-read outcomes. Stable strings; they reach `--json`.
OWNERS_AVAILABLE = "available"
OWNERS_UNAVAILABLE = "unavailable"
OWNERS_NOT_REQUESTED = "not_requested"

#: Refresh-history read outcomes. The same two words the board uses for every
#: other source, so one vocabulary describes every degraded column (ADR §6).
REFRESH_READ = "read"
REFRESH_UNAVAILABLE = "unavailable"
#: A cache-only read found no snapshot: never asked on this machine. Unread
#: like `unavailable`, but a screen reads it from the tenant rather than
#: waiting for the next check.
REFRESH_NOT_CACHED = "not_cached"

#: Reports read outcomes, and refresh-schedule read outcomes. The same two
#: words again: every degraded source in this tool says `read` or `unavailable`,
#: so a renderer never has to learn a third vocabulary to know what it may
#: claim.
REPORTS_READ = "read"
REPORTS_UNAVAILABLE = "unavailable"
SCHEDULE_READ = "read"
SCHEDULE_UNAVAILABLE = "unavailable"

#: Budget and cache key for the reads the `fs connect` picker makes. The wizard has
#: no saved profile yet, so its calls cannot be charged to one — but they are
#: real calls against a real tenant and must still be counted somewhere, and two
#: tenants must not share one allowance.
DISCOVERY_PREFIX = "fs-init"


def open_client(
    profile: Profile,
    *,
    fresh: bool = False,
    cached_only: bool = False,
    token_provider: Callable[[], str] | None = None,
) -> FabricClient:
    """The one place an estate read builds its transport.

    `fresh` is the root `--fresh` flag arriving at the layer that can act on
    it: it bypasses the read side of the snapshot cache and goes to the tenant.
    `cached_only` is the opposite: the snapshot or nothing, never the tenant.
    """
    return FabricClient(
        profile, fresh=fresh, cached_only=cached_only, token_provider=token_provider
    )


@dataclass(frozen=True)
class Provenance:
    """Where an answer came from, and how old it is.

    Carried beside every read because a cached row and a live row look
    identical on screen otherwise, and a stale one has to say so (ADR §6).
    """

    fetched_utc: datetime | None = None
    from_cache: bool = False
    stale: bool = False

    @classmethod
    def of(cls, read: Read) -> Provenance:
        return cls(
            fetched_utc=read.fetched_utc,
            from_cache=read.from_cache,
            stale=read.stale,
        )

    @property
    def label(self) -> str:
        if not self.from_cache:
            return "live"
        return "cached, stale" if self.stale else "cached"

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.label,
            "fetched_utc": (
                self.fetched_utc.isoformat() if self.fetched_utc else None
            ),
            "from_cache": self.from_cache,
            "stale": self.stale,
        }


@dataclass(frozen=True)
class WorkspaceListing:
    """Every workspace one profile's account can see."""

    profile: str
    workspaces: tuple[WorkspaceInfo, ...] = ()
    provenance: Provenance = Provenance()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ItemListing:
    """One workspace's typed inventory, and what its owner read did."""

    workspace_id: str
    items: tuple[ItemInfo, ...] = ()
    provenance: Provenance = Provenance()
    owner_status: str = OWNERS_NOT_REQUESTED
    notes: tuple[str, ...] = ()
    #: Why the owner read failed, on its own. `notes` also holds what other
    #: reads said, so a caller that names the owner call reads it from here.
    owner_detail: str = ""


def list_workspaces(
    profile: Profile,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
) -> WorkspaceListing:
    """Workspaces visible to this profile. Raises `RestError` when unreadable."""
    if client is not None:
        return _workspaces(profile, client)
    with open_client(profile, fresh=fresh) as opened:
        return _workspaces(profile, opened)


def _workspaces(profile: Profile, client: FabricClient) -> WorkspaceListing:
    read = client.workspaces()
    return WorkspaceListing(
        profile=profile.name,
        workspaces=parse_workspaces(read.rows),
        provenance=Provenance.of(read),
        notes=tuple(client.revalidation_notes),
    )


def list_items(
    profile: Profile,
    workspace_id: str,
    *,
    fresh: bool = False,
    owners: bool = True,
    client: FabricClient | None = None,
    held: Callable[[], bool] | None = None,
) -> ItemListing:
    """One workspace's items, with `configuredBy` merged in when it can be read.

    The owner read is a second endpoint and a second failure mode. It never
    fails the inventory: a principal without access to the datasets API still
    gets its item list, with the owner column unknown and a note saying why.

    `held` is asked between the two reads. When it says the budget holds the
    next call, the owner read is not sent: the owners are `unavailable`.
    """
    if client is not None:
        return _items(client, workspace_id, owners=owners, held=held)
    with open_client(profile, fresh=fresh) as opened:
        return _items(opened, workspace_id, owners=owners, held=held)


#: `ItemListing.owner_detail` when the budget held the owner read.
OWNERS_HELD = "the budget held the owner read"


def _items(
    client: FabricClient,
    workspace_id: str,
    *,
    owners: bool,
    held: Callable[[], bool] | None = None,
) -> ItemListing:
    read = client.items(workspace_id)
    owner_map: dict[str, str] = {}
    status = OWNERS_NOT_REQUESTED
    notes = []
    detail = ""
    if owners and held is not None and held():
        status, detail = OWNERS_UNAVAILABLE, OWNERS_HELD
        notes.append(f"owners unavailable for {workspace_id}: {detail}")
    elif owners:
        try:
            owner_map = parse_owners(client.datasets(workspace_id).rows)
            status = OWNERS_AVAILABLE
        except RestError as exc:
            status = OWNERS_UNAVAILABLE
            detail = str(exc)
            notes.append(f"owners unavailable for {workspace_id}: {exc}")
    return ItemListing(
        workspace_id=workspace_id,
        items=parse_items(read.rows, workspace_id=workspace_id, owners=owner_map),
        provenance=Provenance.of(read),
        owner_status=status,
        notes=tuple(notes) + tuple(client.revalidation_notes),
        owner_detail=detail,
    )


@dataclass(frozen=True)
class ReportListing:
    """Which model each report in one workspace reads.

    Only the join, not the reports themselves: the item list already carries
    every report's name, type and id, and a second copy of those from a second
    endpoint is a second thing to keep true. What the items API cannot answer is
    `datasetId`, so that is the one thing this read is for.
    """

    workspace_id: str
    #: `{report id: dataset id}`. A report the map does not name reads no model
    #: this version can see — unknown, never "no model".
    models: Mapping[str, str] = field(default_factory=dict)
    provenance: Provenance = Provenance()
    status: str = REPORTS_READ
    notes: tuple[str, ...] = ()
    detail: str = ""


def list_reports(
    profile: Profile,
    workspace_id: str,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
) -> ReportListing:
    """The report → model join for one workspace. Degrades rather than raising.

    A principal that can list a workspace's items and not its reports is common
    enough that this must not fail the tree: the rows are still there, and the
    pane says `⚠ unknown` for the one line the join would have filled.
    """
    if client is not None:
        return _reports(client, workspace_id)
    with open_client(profile, fresh=fresh) as opened:
        return _reports(opened, workspace_id)


def _reports(client: FabricClient, workspace_id: str) -> ReportListing:
    try:
        read = client.reports(workspace_id)
    except RestError as exc:
        return ReportListing(
            workspace_id=workspace_id,
            status=REPORTS_UNAVAILABLE,
            notes=(f"reports unavailable for {workspace_id}: {exc}",),
            detail=str(exc),
        )
    return ReportListing(
        workspace_id=workspace_id,
        models=parse_report_models(read.rows),
        provenance=Provenance.of(read),
        status=REPORTS_READ,
    )


@dataclass(frozen=True)
class ScheduleListing:
    """One model's scheduled-refresh settings, and whether they were read.

    `rows` stays as the endpoint wrote it. It is a single settings object, and
    `core.refresh.next_scheduled` is the function that reads it — wrapping it in
    a dataclass whose only reader immediately unwraps it would be a type with no
    behaviour, and one more place for the day names to be spelled.
    """

    workspace_id: str
    item_id: str
    rows: tuple[Mapping[str, Any], ...] = ()
    provenance: Provenance = Provenance()
    status: str = SCHEDULE_READ
    notes: tuple[str, ...] = ()
    detail: str = ""


def refresh_schedule(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
) -> ScheduleListing:
    """One model's refresh schedule. Degrades rather than raising.

    `404` and `403` are the ordinary answers here, not the exceptional ones: a
    model with no schedule and a DirectQuery model that cannot have one both
    reply that way. Either is `unavailable`, which the pane renders `⚠ unknown`
    — never `○ schedule off`, which is a claim only an `enabled: false` earns.
    """
    if client is not None:
        return _schedule(client, workspace_id, item_id)
    with open_client(profile, fresh=fresh) as opened:
        return _schedule(opened, workspace_id, item_id)


def _schedule(
    client: FabricClient, workspace_id: str, item_id: str
) -> ScheduleListing:
    try:
        read = client.refresh_schedule(workspace_id, item_id)
    except RestError as exc:
        return ScheduleListing(
            workspace_id=workspace_id,
            item_id=item_id,
            status=SCHEDULE_UNAVAILABLE,
            notes=(f"refresh schedule unavailable for {item_id}: {exc}",),
            detail=str(exc),
        )
    return ScheduleListing(
        workspace_id=workspace_id,
        item_id=item_id,
        rows=tuple(read.rows),
        provenance=Provenance.of(read),
        status=SCHEDULE_READ,
    )


@dataclass(frozen=True)
class RefreshListing:
    """One semantic model's recent refresh runs, and whether they were read.

    A refresh history the principal cannot see is the board's most common
    degraded column: the endpoint answers `401` for a workspace the account can
    list but not read as a dataset. That is `unavailable` with a note, never an
    empty history — an empty history renders as "never refreshed", which is a
    different and much more alarming claim (ADR §6).
    """

    workspace_id: str
    item_id: str
    runs: tuple[RefreshRun, ...] = ()
    provenance: Provenance = Provenance()
    status: str = REFRESH_READ
    notes: tuple[str, ...] = ()
    #: Why the read failed, without the item id in front of it. A board reads
    #: many models per workspace and reports one note for the lot, so it needs
    #: the reason on its own rather than a per-item sentence to unpick.
    detail: str = ""
    #: Why the ended runs did not all reach the activity journal, or `""`. The
    #: read itself is whole either way: the journal is a local log.
    journal_gap: str = ""
    #: The tenant has more job instances than the one page that was read, so
    #: the newest run in `runs` is not certain to be the latest (`list_runs`).
    one_page: bool = False


#: `RefreshListing.journal_gap` when the secret guard refused a row.
JOURNAL_REFUSED = "a row looks like credential material"


def list_refreshes(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
    model: str | None = None,
) -> RefreshListing:
    """Recent refresh runs for one model. Degrades rather than raising.

    Every read that answers writes its ended runs to the activity journal, so
    Blip and Radar fill the same log the sweep fills. `model` is the display
    name the rows carry.
    """
    if client is not None:
        return _refreshes(client, workspace_id, item_id, model=model)
    with open_client(profile, fresh=fresh) as opened:
        return _refreshes(opened, workspace_id, item_id, model=model)


def _refreshes(
    client: FabricClient,
    workspace_id: str,
    item_id: str,
    *,
    model: str | None = None,
) -> RefreshListing:
    try:
        read = client.refresh_history(workspace_id, item_id)
    except RestError as exc:
        return RefreshListing(
            workspace_id=workspace_id,
            item_id=item_id,
            status=(
                REFRESH_NOT_CACHED
                if isinstance(exc, NotCachedError)
                else REFRESH_UNAVAILABLE
            ),
            notes=(f"refresh history unavailable for {item_id}: {exc}",),
            detail=str(exc),
        )
    runs = parse_refresh_history(read.rows)
    gap = ""
    try:
        wrote = activity.journal_refreshes(
            runs,
            profile=client.profile.name,
            tenant_id=client.profile.tenant_id,
            workspace_id=workspace_id,
            item_id=item_id,
            model=model,
        )
        if wrote.refused:
            gap = JOURNAL_REFUSED
    except (activity.ActivityError, sqlite3.Error, OSError) as exc:
        # The journal is a local log. A log that will not take a row never
        # fails the read that was asked for. Only the class name: the message
        # of a database error can hold a path.
        gap = type(exc).__name__
    return RefreshListing(
        workspace_id=workspace_id,
        item_id=item_id,
        runs=runs,
        provenance=Provenance.of(read),
        status=REFRESH_READ,
        journal_gap=gap,
    )


def cached_runs(
    profile: Profile, workspace_id: str, item_id: str, *, run_item: bool = False
) -> tuple[RefreshRun, ...] | None:
    """The run history of one item as this machine's snapshot holds it: a
    model's refresh history, or a run item's job history. Zero tenant calls,
    so no budget rule applies, and no journal row is written. `None` when the
    snapshot holds none, or it will not read (#184, the Logs reason)."""
    try:
        with open_client(profile, cached_only=True) as client:
            if run_item:
                return parse_job_instances(
                    client.job_instances(workspace_id, item_id).rows
                )
            return parse_refresh_history(
                client.refresh_history(workspace_id, item_id).rows
            )
    except Exception:  # noqa: BLE001 - no snapshot, or one that will not read
        return None


# -- run items ----------------------------------------------------------


def list_runs(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
) -> RefreshListing:
    """The job history of one run item. Degrades rather than raising.

    The same listing a model's refresh history gets, with one difference: it
    writes no row to the activity journal.
    """
    if client is not None:
        return _runs(client, workspace_id, item_id)
    with open_client(profile, fresh=fresh) as opened:
        return _runs(opened, workspace_id, item_id)


def _runs(client: FabricClient, workspace_id: str, item_id: str) -> RefreshListing:
    try:
        read = client.job_instances(workspace_id, item_id)
    except RestError as exc:
        return RefreshListing(
            workspace_id=workspace_id,
            item_id=item_id,
            status=(
                REFRESH_NOT_CACHED
                if isinstance(exc, NotCachedError)
                else REFRESH_UNAVAILABLE
            ),
            notes=(f"run history unavailable for {item_id}: {exc}",),
            detail=str(exc),
        )
    return RefreshListing(
        workspace_id=workspace_id,
        item_id=item_id,
        runs=parse_job_instances(read.rows),
        provenance=Provenance.of(read),
        status=REFRESH_READ,
        one_page=read.more,
    )


def run_schedule(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    item_type: str,
    *,
    fresh: bool = False,
    client: FabricClient | None = None,
) -> ScheduleListing:
    """The schedules of one run item. Degrades rather than raising.

    `rows` holds one row for each schedule: `core.runs.next_run` reads them.
    A type that is no run item makes no call and is `unavailable`.
    """
    kind = job_type(item_type)
    if kind is None:
        return ScheduleListing(
            workspace_id=workspace_id,
            item_id=item_id,
            status=SCHEDULE_UNAVAILABLE,
            detail="not a run item",
        )
    if client is not None:
        return _run_schedule(client, workspace_id, item_id, kind)
    with open_client(profile, fresh=fresh) as opened:
        return _run_schedule(opened, workspace_id, item_id, kind)


def _run_schedule(
    client: FabricClient, workspace_id: str, item_id: str, kind: str
) -> ScheduleListing:
    try:
        read = client.job_schedules(workspace_id, item_id, kind)
    except RestError as exc:
        return ScheduleListing(
            workspace_id=workspace_id,
            item_id=item_id,
            status=SCHEDULE_UNAVAILABLE,
            notes=(f"run schedule unavailable for {item_id}: {exc}",),
            detail=str(exc),
        )
    return ScheduleListing(
        workspace_id=workspace_id,
        item_id=item_id,
        rows=tuple(read.rows),
        provenance=Provenance.of(read),
        status=SCHEDULE_READ,
    )


# -- the external sweep -------------------------------------------------

#: How many runs the sweep asks for per model. The call returns the last 60
#: without `$top`; the sweep names that number so the request says what it
#: wants.
SWEEP_HISTORY_TOP = 60


class RestSweep:
    """The sweep backend on the REST client (`core.sweep.EstateSweep`).

    Run history is the one dated source a non-admin account can read, so it is
    the one thing this backend returns: the refresh history of each model, then
    the job history of each run item (`core.runs`). The Fabric item list carries no
    modified date and no "modified by", so `items` has nothing to infer a
    publish from and makes no call. Report views need the admin Activity
    Events API, so `usage` says it cannot answer.

    Every call is a fresh GET through `FabricClient`, so each one is counted
    in the profile's call budget. A spent budget or a throttle ends the read
    at once: the rows already read go back with the stop signal, and no other
    model is asked. A history that fails for any other reason is counted, and
    its cause is kept in short form.

    The sweep keeps Radar's reserve (`core.checks.FLOOR`): it sends no call
    that would take the budget below the floor. It stops there the way it
    stops on a spent budget, so the last calls of the hour stay for Radar.

    Two passes: `refreshes` for every workspace, then `runs` for every
    workspace. One backend is one sweep: it keeps the run items and the model
    count of the first pass for the second.
    """

    #: The sweep asks for usage only when a caller names it.
    reads_usage = False

    def __init__(self) -> None:
        self._jobs: dict[str, tuple[ItemInfo, ...]] = {}
        self._models = 0

    def items(self, *, tenant_id: str, workspace_id: str) -> tuple[()]:
        return ()

    def usage(
        self, *, tenant_id: str, workspace_id: str, window_days: int
    ) -> tuple[()]:
        raise UsageUnavailableError("report views need the admin Activity Events API")

    def refreshes(self, *, account: Profile, workspace_id: str) -> RefreshSweep:
        """The ended refresh runs of every model in one workspace, as rows.

        The first pass. It keeps the run items of the workspace for `runs`.

        A list call that fails for a reason other than the budget or a
        throttle raises: the workspace was not read at all.
        """
        events: list[activity.Event] = []
        models = unread = 0
        cause = ""

        def result(stop: str = "", wait: float | None = None) -> RefreshSweep:
            return RefreshSweep(
                events=tuple(events),
                models=models,
                unread=unread,
                cause=cause,
                stop=stop,
                wait=wait,
            )

        with open_client(account, fresh=True) as client:
            if self._spent(client):
                return result(STOP_BUDGET)
            try:
                listing = _items(client, workspace_id, owners=False)
            except RateBudgetExceededError:
                return result(STOP_BUDGET)
            except ThrottledError as exc:
                return result(STOP_THROTTLED, exc.retry_after)
            targets = [item for item in listing.items if is_model(item.type)]
            models = len(targets)
            self._models += models
            self._jobs[workspace_id] = tuple(
                item for item in listing.items if is_run_item(item.type)
            )
            for item in targets:
                if self._spent(client):
                    return result(STOP_BUDGET)
                try:
                    read = client.refresh_history(
                        workspace_id, item.id, top=SWEEP_HISTORY_TOP
                    )
                except RateBudgetExceededError:
                    return result(STOP_BUDGET)
                except ThrottledError as exc:
                    return result(STOP_THROTTLED, exc.retry_after)
                except RestError as exc:
                    unread += 1
                    # The short form only: no host, no id, no tenant text.
                    cause = cause or call_of(str(exc)) or "unreadable"
                    continue
                events.extend(
                    activity.refresh_events(
                        parse_refresh_history(read.rows),
                        profile=account.name,
                        tenant_id=account.tenant_id,
                        workspace_id=workspace_id,
                        item_id=item.id,
                        model=item.name,
                    )
                )
        return result()

    def runs(self, *, account: Profile, workspace_id: str) -> RefreshSweep:
        """The ended runs of every run item in one workspace, as rows.

        The second pass: `core.sweep.sweep_profile` calls it after `refreshes`
        has read every workspace, so the item list is the one that pass kept
        and no model of any workspace waits behind a run item. One GET for
        each run item, the first page of its job history.

        No read starts when the budget is down to `core.checks.keep`: the
        reserve, and one more read of the models. Blip stops there too. The
        result then holds `STOP_BUDGET` and that number in `keep`.
        """
        jobs = self._jobs.get(workspace_id, ())
        events: list[activity.Event] = []
        unread = 0
        cause = ""
        keep = checks.keep(len(account.workspace_map), self._models)

        def result(stop: str = "", wait: float | None = None) -> RefreshSweep:
            return RefreshSweep(
                events=tuple(events),
                run_items=len(jobs),
                runs_unread=unread,
                runs_cause=cause,
                stop=stop,
                wait=wait,
                keep=keep if stop == STOP_BUDGET else 0,
            )

        if not jobs:
            return result()
        with open_client(account, fresh=True) as client:
            client.keep = keep  # a retry stops there too
            for item in jobs:
                if client.budget.remaining(now=client.now()) <= keep:
                    return result(STOP_BUDGET)
                try:
                    read = client.job_instances(workspace_id, item.id)
                except RateBudgetExceededError:
                    return result(STOP_BUDGET)
                except ThrottledError as exc:
                    return result(STOP_THROTTLED, exc.retry_after)
                except RestError as exc:
                    unread += 1
                    cause = cause or call_of(str(exc)) or "unreadable"
                    continue
                events.extend(
                    activity.refresh_events(
                        parse_job_instances(read.rows),
                        profile=account.name,
                        tenant_id=account.tenant_id,
                        workspace_id=workspace_id,
                        item_id=item.id,
                        model=item.name,
                        item_type=item.type,
                    )
                )
        return result()

    @staticmethod
    def _spent(client: FabricClient) -> bool:
        """No call is left above the reserve that Radar's checks keep."""
        return client.budget.remaining(now=client.now()) <= checks.FLOOR


# -- the `fs connect` picker -----------------------------------------------


def _discovery_profile(result: AuthResult) -> Profile:
    """A stand-in profile for a sign-in that has not been saved yet.

    It exists only to key the rate budget and the snapshot cache. Its
    `token_cache_name` is derived like any other profile's, but nothing is ever
    stored under it: the token for this read comes from the result in hand, not
    from the keychain.
    """
    return Profile(
        name=f"{DISCOVERY_PREFIX}:{result.tenant_id}",
        tenant_id=result.tenant_id,
        client_id="",
        microsoft_account=result.microsoft_account,
    )


def workspaces_for_result(result: AuthResult) -> list[Workspace]:
    """The `fs connect` workspace picker's list, read live from the tenant.

    The token travels from the sign-in straight into one `Authorization` header
    and nowhere else — it is not stored, not passed as an argument, and not
    rendered (ADR §14). The read is always fresh: a wizard that offered a
    cached list would offer the previous account's workspaces.

    A sign-in with no token or no tenant reads nothing and raises: `[]` is
    the answer "the account sees no workspace", and this is none.
    """
    if not result.token or not result.tenant_id:
        raise RestError("the sign-in gave no token or tenant: no list was read")
    profile = _discovery_profile(result)
    with open_client(
        profile, fresh=True, token_provider=lambda: result.token
    ) as client:
        listing = _workspaces(profile, client)
    return [
        Workspace(id=workspace.id, name=workspace.name)
        for workspace in listing.workspaces
    ]
