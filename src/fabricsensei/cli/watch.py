"""The tenant reads the Radar screen runs on a worker thread.

These reads came from the first watch screen (ADR 0002 §2), the tree that
Radar replaced (ADR 0003 §4). The tree is gone, and so is its command name
(ADR 0004 §7). What stays is the part Radar still calls.

**Nothing here touches a widget.** Each function runs on a worker thread and
returns a value that the screen marshals back to the UI thread. Module-level
functions rather than methods, so the recorded transport can exercise them
with no app on screen.

**Three ways a read stops, carried as a value.** A signed-out session, a
throttle and a spent budget come back as a `PollBreak`, never as an exception,
because only the screen can act on one.

**Nothing here writes to a tenant.** Every call is a GET.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from fabricsensei.cli.status import (
    Collection,
    _collect_run_items,
    ago,
    run_items_held,
)
from fabricsensei.core import board, checks, fleet
from fabricsensei.core.inventory import ItemInfo
from fabricsensei.core.profiles import Profile
from fabricsensei.core.refresh import RefreshHealth, summarize
from fabricsensei.core.runs import is_run_item
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import (
    AuthRequiredError,
    NotCachedError,
    RestError,
    ThrottledError,
    short_failure,
)

#: How long a throttle holds the reads when the tenant names no wait, in
#: seconds. Sixty seconds is the fastest a refresh state can meaningfully
#: change, so a shorter hold only spends calls to see the same state.
FOCUS_SECONDS = 60

#: How many calls must be left in the profile's window before a tick may start.
#: A tick can cost seven, and a tier that spent the last of an allowance would
#: leave `fs blip` in another terminal unable to answer at all — the budget is
#: per profile and shared by every command (`fabric.client.RateBudget`).
#: One source: the reserve of `core.checks`.
BUDGET_FLOOR = checks.FLOOR


@dataclass(frozen=True)
class PollBreak:
    """Why a read came back with nothing, in the terms the header speaks.

    Three ways polling stops, and they are not interchangeable: a signed-out
    session needs a human, a throttle needs the tenant's own wait, and a spent
    budget needs ours. Carried as a value from the worker thread rather than
    raised, because the thread must not touch a widget and the header is the
    only thing that acts on any of them.

    A throttle travels as a **duration**, not a moment. The worker has no idea
    what time the screen thinks it is — that is the app's clock — and a deadline
    stamped off a second clock is a pause that ends at the wrong time or never.
    The budget's moment is safe to send whole because it was computed from the
    client's own clock, which the app injected in the first place.
    """

    auth_required: bool = False
    throttled_for: float | None = None
    budget_until: datetime | None = None

    @property
    def any(self) -> bool:
        return bool(
            self.auth_required
            or self.throttled_for is not None
            or self.budget_until is not None
        )



@dataclass(frozen=True)
class WorkspaceLoad:
    """What one worker thread brings back from one workspace."""

    rows: tuple[board.ItemRow, ...] = ()
    error: str = ""
    #: `{model item id: its refresh health}`. Only models whose history read
    #: appear: an absent id is a history that would not answer, which the pane
    #: renders `⚠ unknown` and never as an empty one.
    health: Mapping[str, RefreshHealth] = field(default_factory=dict)
    #: `{model item id: when this read asked for its history}`. Only the models
    #: this read actually asked about — a poll that re-read four of forty must
    #: not restamp the other thirty-six as freshly polled.
    polled: Mapping[str, datetime] = field(default_factory=dict)
    #: Whether the report → model join could be read at all. `False` degrades
    #: one pane line, never the tree (ADR 0001 §6).
    reports_read: bool = True
    pause: PollBreak = PollBreak()
    #: A cache-only read found no snapshot of this workspace: never checked on
    #: this machine, which is not the same as a workspace that would not answer.
    uncached: bool = False
    #: When the tenant answered the items read this load is built on — the
    #: snapshot's age on a cached read, now on a live one.
    checked: datetime | None = None
    #: Models whose refresh history has no snapshot on this machine. Only a
    #: cache-only read can count one; a live read asks the tenant instead.
    #: A run item is never counted: the next check reads it.
    unseen: int = 0


@dataclass(frozen=True)
class HistoryLoad:
    """One model's refresh history, as the focused tier brings it back."""

    item_id: str = ""
    health: RefreshHealth | None = None
    #: Whether the endpoint answered. `False` puts `⚠` on the row: a history
    #: this account cannot read is unknown, and unknown is never healthy.
    read: bool = False
    when: datetime | None = None
    pause: PollBreak = PollBreak()


def _pause_for(exc: RestError) -> PollBreak:
    """One failed read, classified into what it does to the poll clock.

    Only these two classes pause the screen. Every other `RestError` is one
    workspace that would not answer, which degrades a row and leaves the rest of
    the board polling — a `404` on one workspace is not a reason to stop reading
    the other five (ADR 0001 §6).
    """
    if isinstance(exc, AuthRequiredError):
        return PollBreak(auth_required=True)
    if isinstance(exc, ThrottledError):
        # The tenant's own number, honoured as given. A wait it did not name is
        # one we may not invent, so the screen holds for a single tier interval
        # and asks again rather than hammering or stopping for an hour.
        wait = exc.retry_after if exc.retry_after is not None else float(FOCUS_SECONDS)
        return PollBreak(throttled_for=wait)
    return PollBreak()


def _budget_break(client: Any, calls: int = 1) -> PollBreak:
    """Whether this profile's window has room for a tick, and when it will.

    Checked before the batch rather than caught after it: `RateBudget.take`
    raises on the call that runs out, which would leave a tick half-spent and a
    workspace half-read. Asking first costs nothing and keeps a tick atomic.

    `calls` is what the tick spends before it asks again. The stop is at the
    reserve: no call starts that would leave less than `BUDGET_FLOOR`.
    """
    now = client.now()
    if client.budget.remaining(now=now) - BUDGET_FLOOR >= calls:
        return PollBreak()
    return PollBreak(budget_until=client.budget.resumes_at(now=now))


def _throttle_break(client: Any) -> PollBreak:
    """The poll break of a client whose tenant stayed throttled, or none.

    A history that would not read is a row, never an error (`estate`), so a
    throttle inside a batch reaches the screen from here.
    """
    throttled = getattr(client, "throttled", None)
    return _pause_for(throttled) if throttled is not None else PollBreak()


#: The `keep` of a cache-only read. It makes no call, so no budget holds it.
NO_KEEP = -1


def read_runs(
    profile: Profile,
    workspace: str,
    workspace_id: str,
    items: Sequence[ItemInfo],
    client: Any,
    keep: int,
) -> dict[str, RefreshHealth | None]:
    """The job history of each of these run items, by item id. One call each.

    The reads go through `cli.status._collect_run_items`, so Radar and
    `fs --json blip` stop at one rule: no read starts when `keep` calls or
    fewer are left in the budget (`cli.status.run_items_held`).

    An item the budget held has no entry: nothing was asked, so what the last
    read said still stands. The same for each item left after the tenant
    stayed throttled. `None` is a read that brought no history: the
    tenant refused it, or a cache-only read found no snapshot.
    """
    out: dict[str, RefreshHealth | None] = {}
    for item in items:
        if run_items_held(client, keep) or _throttle_break(client).any:
            continue
        collection = Collection()
        _collect_run_items(
            collection,
            profile=profile,
            workspace=workspace,
            workspace_id=workspace_id,
            items=[item],
            client=client,
            keep=keep,
            journal_status=fleet.SOURCE_ABSENT,
        )
        out[item.id] = collection.rows[0].refresh
    return out


def live_reports(profile: Profile, workspace_id: str) -> estate.ReportListing:
    """The report join of one workspace: its snapshot when young, else one
    call that keeps the budget's reserve. Degrades as `estate.list_reports`
    does: a read that fails is the join not read, never an error."""
    try:
        with estate.open_client(profile) as client:
            client.hold_first = True
            return estate.list_reports(profile, workspace_id, client=client)
    except RestError as exc:
        return estate.ReportListing(
            workspace_id=workspace_id,
            status=estate.REPORTS_UNAVAILABLE,
            detail=str(exc),
        )


def load_workspace(
    profile: Profile,
    workspace: str,
    workspace_id: str,
    *,
    fresh: bool = False,
    cached_only: bool = False,
    histories: Sequence[str] | None = None,
    known: Mapping[str, RefreshHealth] | None = None,
    keep: int = 0,
    first: Sequence[str] = (),
    reports_live: bool = False,
) -> WorkspaceLoad:
    """Read one workspace's items, its report joins, and its refresh histories.

    `reports_live` (`fs show`, #87): a cache-only read whose snapshot holds
    the items but not the report join reads the join from the tenant, one
    call (`live_reports`). Else every item's `reports` row would be unknown
    while the workspace counts its reports from the item list.

    Runs on a worker thread and touches no widget — the caller marshals the
    result back to the UI thread. A module-level function rather than a method
    so it can be exercised against the recorded transport with no app on
    screen, which is what makes the loading path testable at all.

    One client for the whole workspace, not one per call: the client carries
    the rate budget and the snapshot cache, and a second one inside the same
    read would double the accounting and halve the cache hits.

    `histories` is what separates an **expand** from a **poll**. `None` reads
    every model's history, which is what opening a workspace and what `R` both
    mean. A sequence reads only those models and carries every other model's
    state over from `known`, which is what the ten-minute tier means: the tree
    keeps a true glyph on all forty rows while the tenant is asked about four.

    A model that is neither in `histories` nor in `known` has never answered, so
    its row says `⚠` rather than inheriting a state from nowhere. That is the
    same rule as everywhere else: unknown is not healthy (ADR 0001 §6).

    A refresh history that will not read degrades its **row**, never the
    workspace: the row says `⚠`, which is not `✓`, and the workspace label counts
    how many rows went that way. The reports call goes the same way — it fills
    one line of one pane, so a principal that cannot make it still gets the whole
    tree.

    The `RefreshHealth` of every model is carried back beside its row rather
    than reduced to a glyph and thrown away. The pane needs the durations, the
    run states and the failure reason, and re-reading the history to get them
    would let the tree and the pane disagree about the same model.

    The run items are read after every model of the workspace, one call for
    each (`read_runs`). `keep` is what stays in the budget while they are
    read. A run item the budget held keeps the state the last read gave it. A
    run item with no state at all has no entry in `health`, so its row says
    `⚠`, as a model that was not read does.

    No call of this read leaves less than the reserve. The budget is asked
    before each list and each history, and the histories are cut to what fits
    (`checks.fit`): `first` names the models that are read before the rest,
    the due and the running ones. A model that was cut keeps its last state.
    """
    carried = dict(known or {})
    wanted = None if histories is None else set(histories)
    try:
        with estate.open_client(
            profile, fresh=fresh, cached_only=cached_only
        ) as client:
            # A cache-only read makes no call, so it has no budget to check.
            # The three lists of a workspace must fit above the reserve.
            spent = (
                PollBreak()
                if cached_only
                else _budget_break(client, checks.cost(1, 0))
            )
            if spent.any:
                return WorkspaceLoad(pause=spent)
            # Radar's workers run side by side (a check, a schedule read). So
            # the first call of each read keeps the reserve too, in one step
            # with its record: the check above is not enough for two threads.
            client.hold_first = True
            # A retry or a next page inside this read spends more than was
            # counted. So the budget is asked again before each list and each
            # history: the first one it holds cuts the read there.
            cut: list[PollBreak] = []

            def held() -> bool:
                spent = PollBreak() if cached_only else _budget_break(client)
                if spent.any:
                    cut.append(spent)
                return spent.any

            listing = estate.list_items(
                profile, workspace_id, client=client, held=held
            )
            checked = listing.provenance.fetched_utc
            owners_known = listing.owner_status == estate.OWNERS_AVAILABLE
            # One call for the whole workspace: `datasetId` on these rows is
            # the join for every report in it, and asking per report would
            # spend the rate budget on an answer one GET already gave.
            if held():
                reports = estate.ReportListing(
                    workspace_id=workspace_id, status=estate.REPORTS_UNAVAILABLE
                )
            else:
                reports = estate.list_reports(profile, workspace_id, client=client)
                if (
                    cached_only
                    and reports_live
                    and reports.status != estate.REPORTS_READ
                ):
                    reports = live_reports(profile, workspace_id)
            reports_read = reports.status == estate.REPORTS_READ
            rows: list[board.ItemRow] = []
            health: dict[str, RefreshHealth] = {}
            polled: dict[str, datetime] = {}
            unseen = 0
            # The histories this read asks for, cut to what fits above the
            # reserve (`checks.fit`). A model that did not fit is not asked:
            # it keeps what the last read said, and the read ends as a spent
            # budget.
            reading = [
                item.id
                for item in listing.items
                if board.is_model(item.type) and (wanted is None or item.id in wanted)
            ]
            if not cached_only:
                now = client.now()
                room = max(0, client.budget.remaining(now=now) - BUDGET_FLOOR)
                if len(reading) > room:
                    # `first` (due or running) is never cut for the rest.
                    reading = checks.fit(reading, first, room, now)
                    cut.append(
                        PollBreak(budget_until=client.budget.resumes_at(now=now))
                    )
            for item in listing.items:
                if is_run_item(item.type):
                    continue  # read below, after every model
                if not board.is_model(item.type):
                    # No refresh endpoint exists for it, so none is called. The
                    # age it carries is when the tenant last saw it change.
                    rows.append(
                        board.ItemRow(
                            name=item.name,
                            type=item.type,
                            item_id=item.id,
                            workspace=workspace,
                            workspace_id=workspace_id,
                            personal=False,  # set once for the load, below
                            profile=profile.name,
                            ago=ago(item.modified_utc),
                            modified_utc=item.modified_utc,
                            dataset_id=reports.models.get(item.id, ""),
                        )
                    )
                    continue
                if (
                    item.id in reading
                    and not _throttle_break(client).any
                    and not held()
                ):
                    history = estate.list_refreshes(
                        profile, workspace_id, item.id, client=client, model=item.name
                    )
                    read = history.status == estate.REFRESH_READ
                    summary = summarize(history.runs) if read else None
                    polled[item.id] = client.now()
                    if history.status == estate.REFRESH_NOT_CACHED:
                        unseen += 1
                else:
                    # Not this tick's turn, cut by the budget, or left after a
                    # throttle. What the last read said still stands
                    # — and if nothing has ever read it, `None` keeps the row on
                    # `⚠` rather than inventing a state for it.
                    summary = carried.get(item.id)
                    read = summary is not None
                if summary is not None:
                    health[item.id] = summary
                # An empty history leaves the state `None`, which the row
                # renders as `⚠`: never refreshed is an answer worth seeing,
                # not a blank. `RefreshHealth.when` is already `None` there, so
                # the age comes back `⚠ unknown` from the one `ago` the board
                # and the screen share.
                ran = summary is not None and summary.latest is not None
                rows.append(
                    board.ItemRow(
                        name=item.name,
                        type=item.type,
                        item_id=item.id,
                        workspace=workspace,
                        workspace_id=workspace_id,
                        personal=False,  # set once for the load, below
                        profile=profile.name,
                        state=summary.state if ran and summary else None,
                        state_read=read,
                        ago=ago(summary.when if summary else None),
                        owner=item.owner if owners_known else None,
                        modified_utc=item.modified_utc,
                    )
                )
            found = fleet.run_items(listing.items)
            asked = [item for item in found if wanted is None or item.id in wanted]
            ran = read_runs(
                profile,
                workspace,
                workspace_id,
                asked,
                client,
                NO_KEEP if cached_only else keep,
            )
            for item in found:
                # Not this check's turn, or held by the budget: what the last
                # read said still stands. A run item never counts as `unseen`:
                # one the budget holds or the tenant refuses never gets a
                # snapshot, and must not make every open a live read. The next
                # check asks for it (`checks.due`).
                summary = ran[item.id] if item.id in ran else carried.get(item.id)
                if summary is not None:
                    health[item.id] = summary
                if item.id in ran:
                    polled[item.id] = client.now()
                rows.append(
                    board.ItemRow(
                        name=item.name,
                        type=item.type,
                        item_id=item.id,
                        workspace=workspace,
                        workspace_id=workspace_id,
                        personal=False,  # set once for the load, below
                        profile=profile.name,
                        state=summary.state if summary else None,
                        state_read=summary is not None,
                        ago=ago(summary.when if summary else None),
                        modified_utc=item.modified_utc,
                    )
                )
            # Whether this is the account's own "My workspace": asked once for
            # the load, after its reads, not once for each row. A read that
            # met a 401 may have learned the type, and every row says it.
            if client.is_personal(workspace_id):
                rows = [replace(row, personal=True) for row in rows]
            # A throttle stops the rest of this client. It goes before a cut.
            pause = _throttle_break(client)
            if not pause.any and cut:
                pause = cut[0]
    except NotCachedError as exc:
        return WorkspaceLoad(error=short_failure(str(exc)), uncached=True)
    except RestError as exc:
        # The text goes on a screen (Radar's hint line), so it is the short
        # call: no host, no path and no id.
        return WorkspaceLoad(
            error=short_failure(str(exc)), pause=_pause_for(exc)
        )
    return WorkspaceLoad(
        rows=tuple(board.sort_rows(rows)),
        health=health,
        polled=polled,
        reports_read=reports_read,
        checked=checked,
        unseen=unseen,
        pause=pause,
    )


def load_history(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    *,
    fresh: bool = True,
    model: str | None = None,
) -> HistoryLoad:
    """One model's refresh history — the whole cost of the focused tier.

    `fresh=True` by default, and that is the point of the tier: the row the
    operator is looking at is the one place a cached answer is not good enough,
    and the snapshot TTL would otherwise serve the same history back for two
    minutes while they watch a refresh they know is running.

    One call. Not the workspace, not its reports, not its other models — the
    focused item is one row, and reading its neighbours because the cursor
    happens to sit above them is how a per-row tier becomes a per-workspace one.
    """
    try:
        with estate.open_client(profile, fresh=fresh) as client:
            spent = _budget_break(client)
            if spent.any:
                return HistoryLoad(item_id=item_id, pause=spent)
            client.hold_first = True  # the check and the spend are one step
            listing = estate.list_refreshes(
                profile, workspace_id, item_id, client=client, model=model
            )
            read = listing.status == estate.REFRESH_READ
            return HistoryLoad(
                item_id=item_id,
                health=summarize(listing.runs) if read else None,
                read=read,
                when=client.now(),
                pause=_throttle_break(client),
            )
    except RestError as exc:
        return HistoryLoad(
            item_id=item_id, pause=_pause_for(exc)
        )


def load_run_history(profile: Profile, row: board.ItemRow, *, keep: int) -> HistoryLoad:
    """One run item's job history, read fresh: `load_history` for a run item.

    One call, through `read_runs`, so it stops at the budget rule every other
    read of a run item stops at.
    """
    item = ItemInfo(
        id=row.item_id, name=row.name, type=row.type, workspace_id=row.workspace_id
    )
    try:
        with estate.open_client(profile, fresh=True) as client:
            spent = _budget_break(client)
            if spent.any:
                return HistoryLoad(item_id=row.item_id, pause=spent)
            client.hold_first = True  # the check and the spend are one step
            health = read_runs(
                profile, row.workspace, row.workspace_id, [item], client, keep
            ).get(row.item_id)
            return HistoryLoad(
                item_id=row.item_id,
                health=health,
                read=health is not None,
                when=client.now(),
                pause=_throttle_break(client),
            )
    except RestError as exc:
        return HistoryLoad(item_id=row.item_id, pause=_pause_for(exc))


def load_schedule(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    *,
    fresh: bool = False,
    cached_only: bool = False,
    item_type: str = "",
) -> tuple[Mapping[str, Any], ...] | None:
    """One model's refresh schedule, or `None` when it could not be read.

    With the `item_type` of a run item, it is the job schedules of that item
    (`estate.run_schedule`), one row for each schedule.

    `None` covers both ways this read ends without an answer — the endpoint
    refused, or the transport did — because the pane renders them identically:
    `⚠ unknown`, which is never `○ schedule off`. A model with no schedule and a
    model whose schedule we may not see look the same from here, and claiming
    the first when it might be the second is exactly the guess ADR 0001 §6
    forbids.
    """
    try:
        with estate.open_client(
            profile, fresh=fresh, cached_only=cached_only
        ) as client:
            if is_run_item(item_type):
                listing = estate.run_schedule(
                    profile, workspace_id, item_id, item_type, client=client
                )
            else:
                listing = estate.refresh_schedule(
                    profile, workspace_id, item_id, client=client
                )
    except RestError:
        return None
    if listing.status != estate.SCHEDULE_READ:
        return None
    return listing.rows
