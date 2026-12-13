"""`fs blip` — the one-glance check, and the fleet board
that a state filter prints.

**Blip** is one fresh read (`fresh=True`, no cache) printed in the locked
receipt shape of ADR 0003 §5 (`cli/screens/blip.py`). A state filter
(`--failed --stale --drift --anomaly --changed`) prints the board instead,
because the receipt has no column for drift or age (ADR 0004 §7). `--json` is
one contract for both.

**The board** is one table across every profile: client, model, last refresh
with its duration trend and anomaly flag, drift, owner drift, last publish, and
last activity. Bare `fs` printed it until v0.3. It is the start screen now
(`cli/screens/start.py`), so every board is a fresh read under a filter.

**Print-and-exit, with no loop at all** (ADR 0002 §2). `--watch` used to live
here and re-render this table on a timer; it is gone. The one watching surface
in the tool is `fs radar` (`cli/radar.py`), a screen rather than a table
redrawn every thirty seconds. Two
watching surfaces means two polling policies, two exit-code rules and two
places to fix a wrong glyph, and the second one is always the stale one. This
module renders once and returns, which is what a shell, a pipe and an agent can
all use.

**Every read here is fresh.** The cache-first board went with bare `fs`: no
command prints a board from the snapshot alone any more. `collect(fresh=False)`
still reads through the cache for a caller that wants it.

**Reads only.** The refresh column reports history. Triggering a refresh is a
remote mutation and arrives behind the writes gate in a later version (ADR §7);
nothing in this module can change a tenant.

Exit codes (ADR §4), read against what the caller asked for:

- `0` — the board printed. A column nobody asked about being unknown is still
  `0`: an unknown is not a finding (ADR §6).
- `1` — findings: a failed refresh, drift, owner drift, or a duration anomaly —
  or, under filters, any row that matched.
- `2` — the question could not be answered at all: no profile, no linked
  workspace, nothing readable, or a filter the caller named whose source
  answered for no row on the board.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated, Any

import typer
from rich.table import Table

from fabricsensei.cli import render
from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    NARROWING_ORIGINS,
    AppContext,
    app_context,
)
from fabricsensei.cli.render import console, emit_json, safe_text, short_actor
from fabricsensei.cli.screens import blip as blip_screen
from fabricsensei.cli.tokens import (
    DIM,
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_RUNNING,
    GLYPH_WARN,
    MODEL_MAX,
    NONE_DASH,
    TEAL,
    UNKNOWN,
    WORKSPACE_MAX,
    add_column,
    duration,
    health_glyph,
    health_style,
    sparkline,
    styled_table,
    truncate_middle,
)
from fabricsensei.core import activity as journal
from fabricsensei.core import checks, contract, fleet
from fabricsensei.core.profiles import Profile, ProfileError, same_tenant
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    summarize,
)
from fabricsensei.core.runs import next_run, summarize_runs, type_word
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of, short_call

#: The `--json` envelope version. A consumer pins on this, not on the shape.
#: `schema` is the older name of `schema_version`: one number (#104).
JSON_SCHEMA = contract.SCHEMA_VERSION


# -- formatting ---------------------------------------------------------


def ago(moment: datetime | None) -> str:
    """How long ago something happened, in one column's worth of characters.

    A moment in the future is rendered as such rather than as a negative age:
    tenant clocks and local clocks disagree, and `-3m ago` reads as a bug.
    """
    if moment is None:
        return UNKNOWN
    seconds = (datetime.now(UTC) - moment.astimezone(UTC)).total_seconds()
    if seconds < 0:
        return "in the future"
    if seconds < 90:
        return "just now"
    minutes = seconds / 60
    if minutes < 60:
        return f"{int(minutes)}m ago"
    hours = minutes / 60
    if hours < 48:
        return f"{int(hours)}h ago"
    return f"{int(hours / 24)}d ago"


_REFRESH_GLYPH = {
    STATE_OK: GLYPH_PASS,
    STATE_FAILED: GLYPH_FAIL,
    STATE_RUNNING: GLYPH_RUNNING,
    STATE_DISABLED: GLYPH_OFF,
}


def refresh_cell(row: fleet.BoardRow) -> str:
    """LAST RUN: state and when, or an honest unknown.

    An undated failure is appended rather than allowed to disappear: it cannot
    be ordered, so it is not the latest run, but it is still an outage.

    A disabled schedule reads `○ schedule off` rather than an age. The tenant
    stamps that row when the schedule was turned off, and "34d ago" beside a
    model nobody schedules describes the setting, not the data.
    """
    if not row.refresh_read:
        return UNKNOWN
    health = row.refresh
    undated = (
        f" {GLYPH_FAIL} {health.undated_failures} undated"
        if health.undated_failures
        else ""
    )
    if row.never_ran:
        # A run item whose job history holds no run (the lock of #140). No
        # filter selects such a row today, so no board prints this cell yet.
        return f"{GLYPH_OFF} never run"
    if health.latest is None:
        return f"{GLYPH_WARN} never{undated}"
    if not health.answered:
        # The endpoint answered with a status word this version cannot map.
        # Unknown, never green: guessing here is how a board lies.
        return f"{UNKNOWN}{undated}"
    glyph = _REFRESH_GLYPH.get(health.state, GLYPH_WARN)
    if health.state == STATE_DISABLED:
        return f"{glyph} schedule off{undated}"
    return f"{glyph} {ago(health.when)}{undated}"


def duration_cell(row: fleet.BoardRow) -> str:
    """DURATION: the latest run, its trend, and the anomaly flag.

    The sparkline is successful runs only, oldest to newest — a failure that
    stopped after ten seconds is not a fast refresh (`core.refresh`).
    """
    if not row.refresh_known:
        return UNKNOWN
    health = row.refresh
    if health.state == STATE_DISABLED:
        # The tenant stamps a disabled row's start and end identically, so the
        # arithmetic answers `0s` — which reads as a refresh that took no time
        # rather than as the refresh that never ran. Empty **but known**, so it
        # is the em dash and not `⚠ unknown` (`cli/tokens.py`).
        return NONE_DASH
    parts = [duration(health.duration_seconds)]
    trend = sparkline(health.durations)
    if trend:
        parts.append(trend)
    if health.anomaly:
        parts.append(f"{GLYPH_WARN} {duration(health.average_seconds)} avg")
    return " ".join(parts)


def drift_cell(row: fleet.BoardRow) -> str:
    """DRIFT: the journal against the tenant's `modifiedDate`."""
    if row.is_run_item:
        # No meaning for a run item: empty but known, never `⚠ unknown`.
        return NONE_DASH
    drifted = row.drift
    if drifted is None:
        return UNKNOWN
    if not drifted:
        return f"{GLYPH_PASS} in sync"
    return f"{GLYPH_WARN} {ago(row.modified_utc)}"


def owner_cell(row: fleet.BoardRow) -> str:
    """OWNER: who the tenant says owns it, and whether that is expected.

    The domain is dropped here, unlike `fs clients list`: inside one workspace
    the local part identifies a person, and the board has eight other columns
    to fit. The full UPN is one `--json` away.
    """
    if row.is_run_item:
        # No owner is read for a run item: nothing was asked.
        return NONE_DASH
    drifted = row.owner_drift
    if drifted is None:
        return UNKNOWN if row.owner is None else short_actor(row.owner)
    glyph = GLYPH_WARN if drifted else GLYPH_PASS
    return f"{glyph} {short_actor(row.owner)}"


def publish_cell(row: fleet.BoardRow) -> str:
    """LAST PUBLISH: the newest publish row in the journal."""
    if not row.journal.known:
        return UNKNOWN
    event = row.journal.last_publish
    if event is None:
        return NONE_DASH
    suffix = f" {GLYPH_WARN} inferred" if event.inferred else ""
    return f"{ago(event.when)}{suffix}"


def activity_cell(row: fleet.BoardRow) -> str:
    """LAST ACTIVITY: the newest journal row of any kind, fs-made or detected."""
    if not row.journal.known:
        return UNKNOWN
    event = row.journal.last_activity
    if event is None:
        return NONE_DASH
    suffix = f" {GLYPH_WARN} inferred" if event.inferred else ""
    return f"{event.action} {ago(event.when)}{suffix}"


# -- collection ---------------------------------------------------------


@dataclass
class Collection:
    """One pass over the estate: the rows, and how the reads went.

    The clients it opened stay **open** until `close()`. That is the whole
    cache-first contract: closing a client joins the background revalidation it
    started, so closing before the paint would put a slow tenant between the
    operator and a board that was already sitting in local state.
    """

    rows: list[fleet.BoardRow] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    #: The rows whose history the tenant did not answer, by (profile,
    #: workspace id, item id) → the short call. `--json` lists them in
    #: `unreadable` (#87); the print keeps its one note per workspace.
    unread: dict[tuple[str, str, str], str] = field(default_factory=dict)
    from_cache: bool = False
    stale: bool = False
    profiles_seen: int = 0
    #: Workspaces that answered their items call. Zero of them with rows also
    #: zero is "nothing could be read"; some of them with no rows is the very
    #: different "read it, and there is no semantic model here".
    workspaces_read: int = 0
    fetched_utc: datetime | None = None
    clients: list[tuple[str, Any]] = field(default_factory=list)

    def close(self) -> None:
        """Join every revalidation, then collect what it had to say.

        Idempotent, and safe to call from a `finally`: a board that raised
        mid-render must not leave a worker thread behind.
        """
        pending, self.clients = self.clients, []
        for name, client in pending:
            try:
                client.close()
            finally:
                if client.revalidation_notes:
                    self.notes.extend(
                        f"{name}: {short_call(note)}"
                        for note in client.revalidation_notes
                    )

    def note_provenance(self, provenance: estate.Provenance) -> None:
        if provenance.from_cache:
            self.from_cache = True
        if provenance.stale:
            self.stale = True
        moment = provenance.fetched_utc
        if moment is not None and (
            self.fetched_utc is None or moment < self.fetched_utc
        ):
            self.fetched_utc = moment


def _journal_index(
    tenants: dict[str, str] | None = None,
) -> tuple[dict[tuple[str, str, str], list[journal.Event]], str]:
    """The whole activity log, indexed, plus whether it could be read.

    Read once for the fleet rather than per model: it is a local table, and one
    query beats one per row. A log that will not open is `unavailable`, which
    renders as `⚠ unknown` — never as "nothing ever happened".

    Rows made from refresh history are left out. The board has LAST RUN for
    them, and the read that draws the board is the read that writes them: with
    them in, LAST ACTIVITY and `--changed` would name every model that
    refreshes. The query leaves them out, so a journal that grows with every
    read does not slow the board. Rows made from job history are left out too:
    no row of the board takes anything from them.
    """
    try:
        events = journal.query(
            limit=None,
            exclude_basis=(journal.BASIS_REFRESH_HISTORY, journal.BASIS_JOB_HISTORY),
        )
    except (journal.ActivityError, OSError):
        return {}, fleet.SOURCE_UNAVAILABLE
    # A client name reused for another tenant: the old tenant's rows are not
    # this client's.
    if tenants:
        events = [
            event
            for event in events
            if event.profile not in tenants
            or same_tenant(event.tenant_id) == same_tenant(tenants[event.profile])
        ]
    return fleet.index_events(events), fleet.SOURCE_READ


def collect(
    context: AppContext,
    targets: list[Profile],
    *,
    fresh: bool,
    named: str | None = None,
    next_runs: bool = False,
) -> Collection:
    """Read every target profile's linked workspaces into board rows.

    The scope is `workspace_map`, not everything the account can see: the board
    is about the estate an operator manages, and a workspace nobody linked has
    no local project to drift from.

    The job history of each run item (`core.runs`) is read too: one call for
    each. They are read after every model of the profile, so a model never
    loses a call to a run item. `named` is the name of a scope: only a run
    item with that name is read. `next_runs` also reads the schedules of each
    run item, one call for each, after every job history of the profile.
    """
    collection = Collection(profiles_seen=len(targets))
    index, journal_status = _journal_index(
        {profile.name: profile.tenant_id for profile in targets}
    )

    for profile in targets:
        if not profile.workspace_map:
            collection.notes.append(
                f"{profile.name}: no linked workspace — add one with "
                "`fs clients link <workspace>`."
            )
            continue
        try:
            client = estate.open_client(profile, fresh=fresh)
        except RestError as exc:
            collection.unreadable.append((profile.name, short_call(str(exc))))
            continue
        # Deliberately not a `with`: the caller paints first and closes after.
        collection.clients.append((profile.name, client))
        waiting = []
        before = len(collection.rows)
        for name, workspace_id in sorted(profile.workspace_map.items()):
            found = _collect_workspace(
                collection,
                profile=profile,
                workspace=name,
                workspace_id=workspace_id,
                client=client,
                index=index,
                journal_status=journal_status,
            )
            if named:
                wanted = named.casefold()
                found = tuple(i for i in found if i.name.casefold() == wanted)
            waiting.append((name, workspace_id, found))
        # What stays in the budget: Radar's reserve, and one more read of this
        # client's models (the item list and the owners of each workspace, one
        # history for each model). The next Blip can then still read them.
        models = len(collection.rows) - before
        keep = checks.keep(len(profile.workspace_map), models)
        first = len(collection.rows)
        for name, workspace_id, found in waiting:
            _collect_run_items(
                collection,
                profile=profile,
                workspace=name,
                workspace_id=workspace_id,
                items=found,
                client=client,
                keep=keep,
                journal_status=journal_status,
            )
        if next_runs:
            _collect_next_runs(
                collection, profile=profile, client=client, keep=keep, first=first
            )
    return collection


#: How many refresh histories of one workspace Blip reads side by side.
HISTORY_POOL = 4


def _read_histories(
    profile: Profile, workspace_id: str, models: Sequence[Any], client: Any
) -> list[Any]:
    """The refresh history of each model, in the order of `models`.

    Read on a pool of `HISTORY_POOL` when the budget holds a call for each
    model above the reserve, one after the other when it does not. So the
    models that get the last calls of a budget are the same ones on every
    run: the first in the list. Each read writes its runs to the journal,
    which takes one write at a time (`core.activity`). Only these reads run
    on the pool: every row and every note is made after, in this order.
    """

    def read(item: Any) -> Any:
        return estate.list_refreshes(
            profile, workspace_id, item.id, client=client, model=item.name
        )

    if len(models) < 2:
        return [read(item) for item in models]
    room = client.budget.remaining(now=client.now())
    if room <= len(models) + checks.FLOOR:
        return [read(item) for item in models]
    with ThreadPoolExecutor(
        max_workers=HISTORY_POOL, thread_name_prefix="fs-blip"
    ) as pool:
        return list(pool.map(read, models))


#: The note of a run item row whose job history has more than the one page
#: that was read.
ONE_PAGE = (
    "the job history is one page of more: the latest run is not certain."
)


#: The one keep rule, under the name Radar calls it by: `core.checks.keep`.
run_item_keep = checks.keep


def run_items_held(client: Any, keep: int) -> bool:
    """Whether the budget is down to `keep`, so no read of a run item starts."""
    return client.budget.remaining(now=client.now()) <= keep


def _collect_run_items(
    collection: Collection,
    *,
    profile: Profile,
    workspace: str,
    workspace_id: str,
    items: Sequence[Any],
    client: Any,
    keep: int,
    journal_status: str,
) -> None:
    """One workspace's run items, appended to the collection.

    One call for each: its job history. No read starts when `keep` calls or
    fewer are left in the budget; a run item not read for that reason is
    `unavailable`, and a note says so. Nothing here writes the activity
    journal: the sweep writes the runs of a run item. Nothing is read from it
    for the row: a publish and a drift belong to a model.
    """
    blind: list[str] = []
    held = 0
    # A retry of these reads stops at `keep` too, and never under the reserve.
    client.keep = max(keep, checks.FLOOR)
    for item in items:
        read = None
        if run_items_held(client, keep):
            held += 1
        else:
            listing = estate.list_runs(profile, workspace_id, item.id, client=client)
            collection.note_provenance(listing.provenance)
            if listing.status == estate.REFRESH_READ:
                read = listing
            else:
                blind.append(short_call(listing.detail) or "unreadable")
                collection.unread[(profile.name, workspace_id, item.id)] = blind[-1]
        collection.rows.append(
            fleet.BoardRow(
                profile=profile.name,
                workspace=workspace,
                workspace_id=workspace_id,
                model=item.name,
                item_id=item.id,
                accent=profile.accent_color,
                item_type=item.type,
                refresh=summarize_runs(read.runs) if read else None,
                refresh_status=(
                    fleet.SOURCE_READ if read else fleet.SOURCE_UNAVAILABLE
                ),
                modified_utc=item.modified_utc,
                journal=fleet.JournalView(status=journal_status),
                notes=(ONE_PAGE,) if read and read.one_page else (),
            )
        )
    if blind:
        collection.notes.append(
            f"{profile.name}/{workspace}: run history unavailable for "
            f"{len(blind)} of {len(items)} run item(s) — {blind[0]}"
        )
    if held:
        collection.notes.append(
            f"{profile.name}/{workspace}: run history not read for {held} of "
            f"{len(items)} run item(s) — the budget keeps {keep} calls: the "
            f"reserve of {checks.FLOOR}, and one more read of the models."
        )


#: The note of a run item row whose schedules were not read: its
#: `next_run_utc` is null because nothing was read, not because nothing is due.
NEXT_NOT_READ = "the next run was not read."


def _collect_next_runs(
    collection: Collection,
    *,
    profile: Profile,
    client: Any,
    keep: int,
    first: int,
) -> None:
    """The next scheduled run of each run item of one profile.

    One call for each: its schedules. The rows are the ones from `first` on.
    The same stop rule as the job histories, and they come after all of them:
    no read starts when `keep` calls or fewer are left in the budget. A row
    whose schedules were not read keeps `next_run_utc` null and says so in its
    notes. No time is made up.

    A run item whose job history did not read gets no call here: the note of
    that read already says why the row is unknown.
    """
    now = datetime.now(UTC)
    total = len(collection.rows) - first
    blind: list[str] = []
    held = 0
    # A retry of these reads stops at `keep` too, and never under the reserve.
    client.keep = max(keep, checks.FLOOR)
    for index in range(first, len(collection.rows)):
        row = collection.rows[index]
        read = None
        if not row.refresh_read:
            pass
        elif run_items_held(client, keep):
            held += 1
        else:
            listing = estate.run_schedule(
                profile, row.workspace_id, row.item_id, row.item_type, client=client
            )
            if listing.status == estate.SCHEDULE_READ:
                read = listing
            else:
                blind.append(short_call(listing.detail) or "unreadable")
        collection.rows[index] = (
            replace(row, next_run_utc=next_run(read.rows, now=now))
            if read
            else replace(row, notes=(*row.notes, NEXT_NOT_READ))
        )
    if blind:
        collection.notes.append(
            f"{profile.name}: next run unavailable for {len(blind)} of {total} "
            f"run item(s) — {blind[0]}"
        )
    if held:
        collection.notes.append(
            f"{profile.name}: next run not read for {held} of {total} run "
            f"item(s) — the budget keeps {keep} calls: the reserve of "
            f"{checks.FLOOR}, and one more read of the models."
        )


def _collect_workspace(
    collection: Collection,
    *,
    profile: Profile,
    workspace: str,
    workspace_id: str,
    client: Any,
    index: dict[tuple[str, str, str], list[journal.Event]],
    journal_status: str,
) -> tuple[Any, ...]:
    """One workspace's models, appended to the collection. Returns its run
    items, which the caller reads after every model.

    A workspace that will not read is recorded and skipped: the rest of the
    fleet still has a board, and the footer says which client went unread.
    """
    try:
        listing = estate.list_items(profile, workspace_id, client=client)
    except RestError as exc:
        # The short form of the call: a note holds no host and no id.
        collection.unreadable.append(
            (f"{profile.name}/{workspace}", short_call(str(exc)))
        )
        return ()
    collection.note_provenance(listing.provenance)
    collection.workspaces_read += 1
    owners_known = listing.owner_status == estate.OWNERS_AVAILABLE
    if not owners_known:
        # The owner read's own failure, never another read's note.
        call = call_of(listing.owner_detail)
        collection.notes.append(
            f"{profile.name}/{workspace}: owners unavailable"
            f"{f' ({call})' if call else ''} — the OWNER column "
            "is unknown, not empty."
        )

    models = fleet.publishable_models(listing.items)
    # One note per workspace, not one per model. A principal that cannot read
    # the refresh endpoint cannot read it for *any* model in the workspace, and
    # twenty identical lines bury the one note that differs.
    blind: list[str] = []
    # The same rule for a model whose ended runs did not all reach the journal.
    unlogged: list[str] = []

    for item, refreshes in zip(
        models, _read_histories(profile, workspace_id, models, client), strict=True
    ):
        collection.note_provenance(refreshes.provenance)
        if refreshes.status == estate.REFRESH_UNAVAILABLE:
            blind.append(short_call(refreshes.detail) or "unreadable")
            collection.unread[(profile.name, workspace_id, item.id)] = blind[-1]
        if refreshes.journal_gap:
            unlogged.append(refreshes.journal_gap)
        collection.rows.append(
            fleet.BoardRow(
                profile=profile.name,
                workspace=workspace,
                workspace_id=workspace_id,
                model=item.name,
                item_id=item.id,
                accent=profile.accent_color,
                refresh=(
                    None
                    if refreshes.status == estate.REFRESH_UNAVAILABLE
                    else summarize(refreshes.runs)
                ),
                refresh_status=(
                    fleet.SOURCE_READ
                    if refreshes.status == estate.REFRESH_READ
                    else fleet.SOURCE_UNAVAILABLE
                ),
                owner=item.owner if owners_known else None,
                expected_owner=profile.microsoft_account or "",
                modified_utc=item.modified_utc,
                journal=fleet.journal_for(
                    index,
                    profile=profile.name,
                    workspace_id=workspace_id,
                    item_id=item.id,
                    model=item.name,
                    status=journal_status,
                ),
            )
        )

    if blind:
        collection.notes.append(
            f"{profile.name}/{workspace}: refresh history unavailable for "
            f"{len(blind)} of {len(models)} model(s) — {blind[0]}"
        )
    if unlogged:
        collection.notes.append(
            f"{profile.name}/{workspace}: activity journal not written for "
            f"{len(unlogged)} of {len(models)} model(s) — {unlogged[0]}"
        )
    for row in collection.rows:
        if row.workspace_id == workspace_id and row.undated_failure:
            collection.notes.append(
                f"{profile.name}/{workspace}/{row.model}: "
                f"{row.refresh.undated_failures} failed refresh run(s) carry no "
                "start time and cannot be ordered — they are reported, not "
                "ranked, and are never the LAST RUN cell."
            )
    return fleet.run_items(listing.items)


# -- rendering ----------------------------------------------------------


def board_table(rows: list[fleet.BoardRow], *, title: str) -> Table:
    """The board itself. One shape, from the design tokens (ADR §5)."""
    table = styled_table(title=title)
    # The glyph column is one character and never negotiable: it is the column
    # that says what the row is, so it must not be the one rich shrinks away.
    add_column(table, " ", no_wrap=True, width=1)
    add_column(table, "CLIENT")
    # A model name is unique inside a workspace and nowhere else (ADR §6), so
    # the workspace is on screen beside it: two rows reading `acme · Sales`
    # with nothing to tell them apart is a board nobody can act on.
    add_column(table, "WORKSPACE")
    # A row is a model or a run item, and TYPE says which in one plain word
    # (the lock of #140). Two items with one name differ here. One vocabulary
    # for the mixed list: ITEM and LAST RUN.
    add_column(table, "ITEM")
    add_column(table, "TYPE", no_wrap=True)
    add_column(table, "LAST RUN", no_wrap=True)
    add_column(table, "DURATION", no_wrap=True)
    add_column(table, "DRIFT", no_wrap=True)
    add_column(table, "OWNER")
    add_column(table, "LAST PUBLISH", no_wrap=True)
    add_column(table, "LAST ACTIVITY")

    for row in rows:
        table.add_row(
            f"[{health_style(row.health)}]{health_glyph(row.health)}[/]",
            safe_text(row.profile),
            # Truncated here, in cells, before rich sizes the column: a long
            # name loses its middle rather than its tail, and a wide-glyph name
            # cannot overflow the width it was cut to fit (`cli/tokens.py`).
            safe_text(truncate_middle(row.workspace, WORKSPACE_MAX)),
            safe_text(truncate_middle(row.model, MODEL_MAX)),
            type_word(row.item_type),
            safe_text(refresh_cell(row)),
            safe_text(duration_cell(row)),
            safe_text(drift_cell(row)),
            safe_text(owner_cell(row)),
            safe_text(publish_cell(row)),
            safe_text(activity_cell(row)),
        )
    return table


def provenance_line(collection: Collection) -> str:
    """Where the board came from, and whether something newer is on its way."""
    if not collection.from_cache:
        return "read live from the tenant."
    age = ago(collection.fetched_utc)
    if collection.stale:
        return f"painted from cache ({age}); revalidated behind the render."
    return f"painted from cache ({age})."


def print_board(
    collection: Collection,
    rows: list[fleet.BoardRow],
    *,
    title: str,
    filters: fleet.Filters,
    scoped: int,
) -> None:
    """The human-mode render: table, counts, provenance, next command."""
    out = console()
    if not rows:
        out.print("no item matched.", style=DIM)
    else:
        out.print(board_table(rows, title=title))
    tally = fleet.counts(rows)
    out.print(
        f"{len(rows)} item(s) — "
        f"{tally[fleet.HEALTH_OK]} {GLYPH_PASS} · "
        f"{tally[fleet.HEALTH_FAIL]} {GLYPH_FAIL} · "
        f"{tally[fleet.HEALTH_WARN] + tally[fleet.HEALTH_UNKNOWN]} {GLYPH_WARN}"
        f"  ·  {provenance_line(collection)}",
        style=DIM,
    )
    # The bottom line is a command an operator will copy into a shell, and both
    # halves of a scope come from outside: `next_command` quotes it for the
    # shell, `safe_text` neutralises it for rich's markup parser.
    out.print(
        f"→ {safe_text(fleet.next_command(rows, filters, scoped=scoped))}",
        style=f"bold {TEAL}",
    )


def _note(message: str) -> None:
    """A degradation note. Always stderr, so stdout stays a clean contract."""
    console(stderr=True).print(f"{GLYPH_WARN} {safe_text(message)}")


def _unanswered(
    message: str, *, context: AppContext, reason: str
) -> typer.Exit:
    """Exit 2, with stdout always carrying a contract under `--json`."""
    if context.json_mode:
        emit_json(
            {
                "schema": JSON_SCHEMA,
                "error": message,
                "unanswered": [reason],
                "count": 0,
                "rows": [],
            }
        )
        return typer.Exit(EXIT_ERROR)
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    return typer.Exit(EXIT_ERROR)


# -- the command --------------------------------------------------------


def _targets(context: AppContext, client: str | None) -> list[Profile]:
    """The profiles this run covers: one named client, or the whole fleet.

    Three ways to narrow, all of them the scope grammar (ADR §4): a positional
    client, `--profile`/`FS_PROFILE`, or standing in a linked repo. Otherwise
    the board is the fleet — a scope naming a profile that does not exist is an
    error, never a quietly empty board.
    """
    if client:
        return [context.store.get(client)]
    if context.profile is not None and context.origin in NARROWING_ORIGINS:
        return [context.profile]
    return [context.store.profiles[name] for name in sorted(context.store.profiles)]


def _scope_argument(context: AppContext, client: str | None, model: str | None) -> str:
    """This run's scope as one quoted shell argument, or `""` for the fleet.

    A run narrowed by `--profile`, the environment or a linked repo names its
    profile here, so a command the receipt prints selects the same rows from
    any shell. Quoted as `fleet.scope_argument` quotes a row.
    """
    named = client
    if (
        not named
        and context.profile is not None
        and context.origin in NARROWING_ORIGINS
    ):
        named = context.profile.name
    if not named:
        return ""
    return shlex.quote(f"{named}/{model}" if model else named)


def status(  # noqa: PLR0913 - one parameter per flag
    ctx: typer.Context,
    scope: Annotated[
        str | None,
        # Rich parses square brackets as markup, so the grammar is spelled out
        # by example rather than as `<client>[/<model>]`.
        typer.Argument(
            help="Client, or client/item — e.g. acme or acme/sales. The item "
            "is a model or a run item. Defaults to every profile.",
        ),
    ] = None,
    failed: Annotated[
        bool, typer.Option("--failed", help="Only items whose last run failed.")
    ] = False,
    stale: Annotated[
        float | None,
        typer.Option("--stale", help="Only items with no run in N days."),
    ] = None,
    drift: Annotated[
        bool,
        typer.Option("--drift", help="Only models changed since `fs` last published."),
    ] = False,
    anomaly: Annotated[
        bool,
        typer.Option("--anomaly", help="Only items whose last run ran long."),
    ] = False,
    changed: Annotated[
        bool,
        typer.Option(
            "--changed",
            help="Only models changed outside `fs` inside the changed window.",
        ),
    ] = False,
    changed_days: Annotated[
        float,
        typer.Option(
            "--changed-days", help="How far back `--changed` looks, in days."
        ),
    ] = fleet.DEFAULT_CHANGED_DAYS,
) -> None:
    """One fresh check: the newest failed runs, the newest good runs, one line."""
    filters = fleet.Filters(
        failed=failed,
        stale_days=stale,
        drift=drift,
        anomaly=anomaly,
        changed=changed,
        changed_days=changed_days,
    )
    run(ctx, scope, filters, receipt=not filters.any)


def run(
    ctx: typer.Context,
    scope: str | None,
    filters: fleet.Filters,
    *,
    receipt: bool,
) -> None:
    """Read the scope fresh, print it as the receipt or the board, exit with
    its code."""
    context = app_context(ctx)

    try:
        client, model = journal.parse_scope(scope)
    except journal.ActivityError as exc:
        raise _unanswered(str(exc), context=context, reason="scope") from None
    try:
        targets = _targets(context, client)
    except ProfileError as exc:
        raise _unanswered(str(exc), context=context, reason="profile") from None
    if not targets:
        raise _unanswered(
            "no profile to read — run `fs connect`.",
            context=context,
            reason="profile",
        )

    title = "fleet" if not client else f"{safe_text(client)} — board"
    if model:
        title = f"{title} · {safe_text(model)}"

    # One fresh read (ADR 0003 §5): nothing is served from the snapshot here.
    # A print and `--json` read the same rows, run items too, so both give the
    # same exit code. A scope with a name matches a model or a run item. Only
    # `--json` has a key for the next run, so only `--json` reads a schedule.
    collection = collect(
        context, targets, fresh=True, named=model, next_runs=context.json_mode
    )
    try:
        view = _view(collection, model=model, filters=filters)
        collection.close()
        code = _report(
            context,
            collection,
            view,
            filters=filters,
            title=title,
            model=model,
            receipt=receipt,
            scope=_scope_argument(context, client, model),
        )
    finally:
        # Idempotent, and the only thing standing between a crash mid-render
        # and a revalidation thread outliving the command.
        collection.close()
    raise typer.Exit(code)


@dataclass(frozen=True)
class BoardView:
    """One board, at both the stages that matter to the exit code.

    `scoped` is every row the positional scope selected; `rows` is what
    survived the filters. They are kept apart because every honesty question
    below is asked of the *scoped* set: a filter is unanswerable when nothing
    **in scope** could answer it, and `fs acme/Sales --failed` must not be
    rescued by a readable model the caller did not ask about.
    """

    scoped: list[fleet.BoardRow]
    rows: list[fleet.BoardRow]


def _view(
    collection: Collection, *, model: str | None, filters: fleet.Filters
) -> BoardView:
    """Scope first, then filter. The order is the fix, not an optimisation."""
    scoped = collection.rows
    if model:
        wanted = model.casefold()
        scoped = [row for row in scoped if row.model.casefold() == wanted]
    scoped = fleet.sort_rows(scoped)
    return BoardView(scoped=scoped, rows=fleet.sort_rows(
        fleet.apply_filters(scoped, filters)
    ))


def _unread_rows(
    collection: Collection, rows: Sequence[fleet.BoardRow]
) -> list[dict[str, str]]:
    """One `unreadable` entry for each row in scope whose history the
    tenant did not answer (#87): `client/workspace/item` and the call.
    A run item the budget held is not one: it was not asked, and a note says
    so."""
    out = []
    for row in rows:
        why = collection.unread.get((row.profile, row.workspace_id, row.item_id))
        if why is not None:
            out.append(
                {"scope": f"{row.profile}/{row.workspace}/{row.model}", "detail": why}
            )
    return out


def _unanswered_for(
    collection: Collection,
    view: BoardView,
    *,
    filters: fleet.Filters,
    model: str | None,
) -> list[str]:
    """What this run could not answer at all (ADR §4 exit `2`).

    Three distinct nothings, and only two of them are unanswered:

    - nothing could be **read** — no workspace answered its items call,
    - the caller named a **model** the board does not hold,
    - the estate read fine and simply holds no semantic model. That is an
      answer, and answers are exit `0`.
    """
    unanswered = list(fleet.unanswered_filters(view.scoped, filters))
    if not collection.rows and not collection.workspaces_read:
        unanswered.append("estate")
    elif model and not view.scoped:
        unanswered.append("model")
    return unanswered


def _why(unanswered: Sequence[str], model: str | None) -> str:
    """One sentence for what `_unanswered_for` named."""
    parts = []
    for name in unanswered:
        if name == "estate":
            parts.append("no workspace could be read")
        elif name == "model":
            parts.append(f"no model and no run item named {model} in scope")
        else:
            parts.append(f"no row could answer `--{name}`")
    return "; ".join(parts) + "."


def exit_code(
    view: BoardView, *, filters: fleet.Filters, unanswered: Sequence[str]
) -> int:
    """The one exit-code rule, shared by the receipt and by the board.

    Two front doors returning different codes for the same rows is the bug a
    second implementation guarantees, so there is only one.
    """
    if unanswered:
        return EXIT_ERROR
    if filters.any:
        return EXIT_FINDINGS if view.rows else EXIT_CLEAN
    return EXIT_FINDINGS if any(row.findings for row in view.rows) else EXIT_CLEAN


def _report(
    context: AppContext,
    collection: Collection,
    view: BoardView,
    *,
    filters: fleet.Filters,
    title: str,
    model: str | None,
    receipt: bool = False,
    scope: str = "",
) -> int:
    """Render one board and return its exit code.

    `receipt` prints Blip's shape in place of the board; the exit code and the
    `--json` contract are the same for both.
    """
    rows = view.rows
    unanswered = _unanswered_for(
        collection, view, filters=filters, model=model
    )
    if collection.workspaces_read and not collection.rows:
        collection.notes.append(
            "no semantic model in the linked workspaces — the estate read "
            "fine and has nothing to board."
        )
    if unanswered:
        # Exit 2. Under `--json` the object below is also the error envelope,
        # and this is its `error` (`render.end_run`).
        render.unanswered(unanswered[0], _why(unanswered, model))

    if context.json_mode:
        # The command and its prose apart (#87): `next_command` is a command.
        next_command, next_reason = fleet.next_step(
            rows, filters, scoped=len(view.scoped)
        )
        emit_json(
            {
                "schema": JSON_SCHEMA,
                "scope": {
                    "profiles": collection.profiles_seen,
                    "model": model,
                    "in_scope": len(view.scoped),
                },
                "filters": filters.to_dict(),
                "count": len(rows),
                "counts": fleet.counts(rows),
                "worst": fleet.worst_health(rows),
                "provenance": {
                    "from_cache": collection.from_cache,
                    "stale": collection.stale,
                    "fetched_utc": (
                        collection.fetched_utc.isoformat()
                        if collection.fetched_utc
                        else None
                    ),
                },
                "rows": [row.to_dict() for row in rows],
                "unreadable": [
                    *(
                        {"scope": name, "detail": why}
                        for name, why in collection.unreadable
                    ),
                    *_unread_rows(collection, view.scoped),
                ],
                "unanswered": unanswered,
                "notes": list(collection.notes),
                "next_command": next_command,
                "next_reason": next_reason,
            }
        )
    elif receipt:
        out = console()
        out.print(
            blip_screen.blip(
                rows,
                clients=collection.profiles_seen,
                width=out.width,
                scope=scope,
            )
        )
        # The board says `no item matched.`; an empty receipt says nothing,
        # and an exit `2` with no reason is a code nobody can act on.
        if "model" in unanswered:
            collection.notes.append(
                f"no model and no run item named {model} in scope."
            )
    else:
        print_board(
            collection,
            rows,
            title=title,
            filters=filters,
            scoped=len(view.scoped),
        )

    for name, why in collection.unreadable:
        _note(f"{name}: could not be read — {why}")
    for note in collection.notes:
        _note(note)

    return exit_code(view, filters=filters, unanswered=unanswered)

