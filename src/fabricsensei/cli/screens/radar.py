"""Radar — the live view of every client, workspace and item (ADR 0003 §4).

Variant C (Frame), as locked. Left: the mini frame over the scope list. Middle:
one sortable table of models and run items (glyph · item · type · where).
Right: the item's pinned rows, then its actions. A model has eight rows. A run
item has six, and two blank ones under them, so the actions never move.

**It opens on the snapshot, never on a check.** The first paint is the scope
list from local config; the second is every workspace as this machine last saw
it, read from the snapshot cache with zero tenant calls (ADR 0004 §6). Only a
workspace with no snapshot at all is read from the tenant on open, because
there is nothing else to show for it. `R` checks the scope in view.

**Nothing moves** (ADR 0003 §2). The scope list comes from config and never
changes length; the frame is one height for every scope; the pane's rows are
pinned and a row with nothing to say is blank or `—`.

**Every write goes through the gate** (ADR 0004 §5, #146). The pane's four
write rows (`radar_writes.py`) call `cli/gate.run_write` in a worker, with the
typed confirm in the pane: the screen never imports the send step. A
read-only client and a client with no write opt-in are refused before any plan.
Every read of the screen itself is a GET.

**The v0.6 writes** (#149, `radar_space.py`): two more item rows, `Change
parameters` and `Rebind a report` (a model picker first), and the workspace
card: `⏎` on a workspace in the scope list. Its plan takes the place of the
action list, through the same gate and the same pane confirm. The card reads
no tenant when it opens.

**The v0.7 forms** (#154, `radar_forms.py`): `Change schedule` and `Take
over` join the item rows, and the card's `Change access` row opens the access
picker. A form takes the action block's rows; `⏎` hands its one write to the
same `run_write` worker and pane confirm.

**A run item is read inside the budget.** Its job history and its schedules
stop at the rule `fs --json blip` has (`cli.status.run_item_keep`): the reserve
and one more check of the models stay in the budget. A run item that was not
read says `⚠`, as a model that was not read does.

**The fictional fleet** (`FS_PROTOTYPE_FICTIONAL=1`) opens this screen on
`core/demo.py`, with no profile and no read. The scope line says `fictional`.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import events
from textual.app import ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Static

from fabricsensei.cli import deploy as cli_deploy
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import pipeline as cli_pipeline
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR
from fabricsensei.cli.screens import clipboard, layout
from fabricsensei.cli.screens import radar_forms as forms
from fabricsensei.cli.screens import radar_space as space_ui
from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.cli.screens.app import NativeApp
from fabricsensei.cli.screens.brand import HEAD_W, cut, mini_frame, pill
from fabricsensei.cli.screens.fictional import fictional_access, fictional_fleet
from fabricsensei.cli.status import run_item_keep, run_items_held
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_RUNNING,
    KPI_BAD,
    MENU_FG,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
)
from fabricsensei.cli.watch import (
    PollBreak,
    _budget_break,
    _pause_for,
    load_history,
    load_run_history,
    load_schedule,
    load_workspace,
)
from fabricsensei.core import board, checks, gate, radar
from fabricsensei.core.board import LABEL_NEXT, LABEL_NEXT_RUN, WatchScope, fold
from fabricsensei.core.deploy import params as params_core
from fabricsensei.core.deploy import stage as stage_seam
from fabricsensei.core.profiles import Profile
from fabricsensei.core.refresh import RefreshHealth
from fabricsensei.core.runs import job_type
from fabricsensei.core.writes import access as access_write
from fabricsensei.core.writes import deploy as deploy_write
from fabricsensei.core.writes import git as git_write
from fabricsensei.core.writes import rebind as rebind_write
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import (
    AuthRequiredError,
    RateBudgetExceededError,
    RestError,
    ThrottledError,
    call_of,
    short_failure,
)

STATE_STYLE = {
    radar.OK: OK_GREEN,
    radar.FAIL: f"bold {KPI_BAD}",
    radar.WARN: WARN_AMBER,
    radar.OFF: "dim",
    radar.RUNNING: "",
    # An item that never ran sits back, as a schedule that is off does.
    radar.NEVER: "dim",
}

#: The frame's number slots, pinned: clients · workspaces-or-reports · items ·
#: healthy. A slot with no number for this scope stays blank. `items` counts
#: models and run items as one number (ADR 0003 §4).
SLOTS = (("clients",), ("workspaces", "reports"), ("items",), ("healthy",))

#: The pane's fact rows, pinned. A model fills all of them. A run item has six
#: (`board.RUN_LABELS`), and the rest stay blank.
PANE_ROWS = len(board.MODEL_LABELS)

#: The pane's read rows, pinned at the count of a model with a report. An item
#: with fewer reads gets blank rows, so the four write rows under them sit on
#: one row for every item (#146).
READ_ROWS = 4

#: The pane's action rows, pinned: the reads, the four write rows of #146,
#: the two rows of #149, the two v0.7 rows of #154, then `Details as JSON`
#: and `Back`. A run item has fewer, and the rest stay blank. The workspace
#: card pads to the same count.
ACTION_ROWS = READ_ROWS + 4 + 2 + 2 + 2

#: The width of the pane's text when the pane has not been laid out yet.
PANE_TEXT_W = 38

#: How long a confirm in the pane waits for its typed words: the life of a
#: plan hash (ADR 0001 §7). Then it is left, and nothing is sent.
CONFIRM_WAIT = gate.PLAN_HASH_TTL.total_seconds()

#: The pane's own lines about a write (#146).
ONE_WRITE = "one write at a time · wait for its result"
NO_PROFILE = "{client} has no profile on this machine, so nothing is planned."
READ_ONLY = "{client} is read-only, so the gate stops before planning."
STOPPED = "{glyph} the write stopped: {kind}"

#: The pane's own lines about the v0.7 forms (#154).
FORM_HINT = (
    "› {what} · ⏎ plans it through the gate · esc leaves · nothing is sent "
    "before the typed fields"
)
FORM_LEFT = "› left the form · nothing was sent"
FORM_FICTIONAL = "› fictional fleet · nothing is planned or sent"
ACCESS_NOT_LINKED = "{client} does not link {workspace}, so nothing is planned."
MEMBERS_NOT_READ = "{glyph} the members could not be read: {why}"

#: The pane's own lines about the v0.6 writes (#149).
FICTIONAL_SENT = "fictional fleet · the words match · nothing was sent"
FICTIONAL_NO_LINK = "fictional fleet · no link and no command"
FICTIONAL_REBIND = (
    "fictional fleet · fs rebind {client}/{report} --to {client}/{workspace}/{model}"
    " · nothing was sent"
)
CARD_KEYS = "› ↑↓ pick a workspace action · ⏎ run · c copy link · esc back to the list"
PLAN_KEYS = "type to confirm · ⏎ when it matches · ↑↓ scroll the plan · esc leaves"
REFUSED_KEYS = "› the gate refuses this plan · esc leaves · {said}"
PICKER_LEFT = "› left the model picker · nothing was planned"
#: `Change parameters` runs `fs params` in the shell: one `name=value` a line.
ASK_SET = "  name=value to change (⏎ alone: done) › "
NOT_LINKED = "{client} links no workspace for this item."

#: How long the cursor must rest on a model before its schedule is read.
SCHEDULE_DELAY = 0.4

#: How often the screen asks whether a check is due, in seconds. The checks
#: themselves run at the one speed (ADR 0004 §6); this is only the clock.
TICK = 15.0

#: The longest a throttle holds the reads of a client: the budget window. A
#: longer wait from the tenant is asked about again after one hour.
THROTTLE_CAP = timedelta(hours=1)

#: The poll state on the mini frame's scope line (ADR 0004 §6), worst first.
LIVE, BUDGET, THROTTLED, SIGN_IN = "live", "budget", "throttled", "sign-in needed"
POLL_RANK = {SIGN_IN: 0, THROTTLED: 1, BUDGET: 2, LIVE: 3}

class _BudgetHeld(Exception):
    """A read of the access picker stopped at the budget's floor (#154)."""


#: What the scope line says in place of the poll state on the fictional fleet.
FICTIONAL = "fictional"

#: The footer's keys. A narrow footer wraps between two of them (#274).
KEY_PARTS = (
    "↑↓ move",
    "←→ scopes/table/actions",
    "click a header or s/r to sort",
    "⏎ actions",
    "R check now",
    "esc back",
    "q quit",
)
KEYS = layout.JOINT.join(KEY_PARTS)


# -- loading ------------------------------------------------------------


def skeleton(profiles: Sequence[Profile]) -> radar.Estate:
    """Every client and watched workspace, from local config alone."""
    clients = []
    for profile in profiles:
        watched = board.watch_map(profile.watch, profile.workspace_map)
        clients.append(
            radar.Client(
                name=profile.name,
                account=profile.microsoft_account,
                read_only=profile.read_only,
                spaces=tuple(
                    radar.Space(name=name, id=watched[name])
                    for name in sorted(watched, key=fold)
                ),
            )
        )
    return radar.Estate(tuple(clients))


def keep_for(client: radar.Client) -> int:
    """Calls that stay in the budget while this client's run items are read.

    The rule of `fs --json blip` (`cli.status.run_item_keep`), with the cost
    of a Radar check: the reserve, and one more check of the models. A
    workspace this machine never listed counts as `checks.UNSEEN_MODELS`.
    """
    models = sum(
        checks.UNSEEN_MODELS if space.status == radar.UNCACHED else len(space.models)
        for space in client.spaces
    )
    return run_item_keep(len(client.spaces), models, lists=checks.cost(1, 0))


def load_space(
    profile: Profile,
    space: radar.Space,
    *,
    cached_only: bool,
    fresh: bool = False,
    histories: Sequence[str] | None = None,
    keep: int | None = None,
    first: Sequence[str] = (),
    reports_live: bool = False,
) -> tuple[radar.Space, PollBreak]:
    """One workspace, from the snapshot or the tenant, and any poll break.

    `reports_live`: a snapshot read that lacks the report join reads it from
    the tenant (`watch.load_workspace`, `fs show`).

    `histories` makes it a check (ADR 0004 §6): only those items' histories
    are read, and every other item keeps what the last read said.

    `keep` is what stays in the budget while the run items are read
    (`keep_for` of the client). With none given, the workspace is taken as the
    whole client.

    A live read that fails keeps what the snapshot said, marked unreadable:
    an answer from an hour ago is still worth showing, and saying it could not
    be checked is the honest part (ADR 0001 §6).
    """
    known = {m.row.item_id: m.health for m in space.items if m.health is not None}
    if keep is None:
        keep = keep_for(radar.Client(name=profile.name, spaces=(space,)))
    load = load_workspace(
        profile,
        space.name,
        space.id,
        cached_only=cached_only,
        fresh=fresh,
        histories=histories,
        known=known,
        keep=keep,
        # When the budget cuts the histories, the due models (`first`) and the
        # running ones are read before the rest.
        first=[
            *first,
            *(m.row.item_id for m in space.models if m.state == radar.RUNNING),
        ],
        reports_live=reports_live,
    )
    if load.uncached or (load.pause.any and not load.rows and not load.error):
        # Nothing was read (never seen, or the budget stopped it before the
        # first call): the workspace stays as it was, never blanked.
        return space, load.pause
    if load.error:
        return (
            radar.Space(
                name=space.name,
                id=space.id,
                models=space.models,
                reports=space.reports,
                status=radar.UNREADABLE,
                checked=space.checked,
                error=load.error,
                runs=space.runs,
            ),
            load.pause,
        )
    return (
        radar.build_space(
            space.name,
            space.id,
            profile.name,
            load.rows,
            dict(load.health),
            reports_read=load.reports_read,
            checked=load.checked,
            unseen=load.unseen,
            expected_owner=profile.microsoft_account or "",
        ),
        load.pause,
    )


#: What the tenant answers for a model with no schedule, and for a DirectQuery
#: model that cannot have one (`FabricClient.refresh_schedule`).
NO_SCHEDULE_STATUS = frozenset({403, 404})


def read_schedule(
    profile: Profile,
    workspace_id: str,
    item_id: str,
    now: datetime,
    item_type: str = "",
    keep: int = 0,
) -> tuple[Sequence[Any] | None, PollBreak, bool]:
    """One model's schedule from the tenant, with the budget checked first.

    With the `item_type` of a run item it reads the job schedules of that
    item, and only while more than `keep` calls are left in the budget
    (`cli.status.run_items_held`): the rule its job history has. A read that
    the budget kept comes back as an unknown schedule, never as a time.

    The same rule as a workspace check (ADR 0004 §6): no call starts when the
    profile's window is nearly spent. A sign-in needed or a throttle comes back
    as a poll break, so the screen can say so rather than show `⚠ unknown` with
    no reason. Every other refusal is an unknown schedule, as in the pane.

    The last value is true only when the tenant said this model has no
    schedule (`NO_SCHEDULE_STATUS`), and only that answer is kept, for
    `checks.NO_SCHEDULE_FOR`. A server error, a timeout or a body that would
    not parse says nothing about the model, so the next read asks again.
    """
    try:
        with estate_port.open_client(profile) as client:
            spent = _budget_break(client)
            if spent.any:
                return None, spent, False
            # This read runs beside a check: its first call keeps the reserve
            # in one step with its record.
            client.hold_first = True
            job = job_type(item_type)
            if job is None:
                read = client.refresh_schedule(workspace_id, item_id)
            elif run_items_held(client, keep):
                return None, PollBreak(), False
            else:
                # A retry of this read stops at `keep` too.
                client.keep = max(keep, checks.FLOOR)
                read = client.job_schedules(workspace_id, item_id, job)
            return tuple(read.rows), PollBreak(), False
    except (AuthRequiredError, ThrottledError) as exc:
        return None, _pause_for(exc), False
    except RestError as exc:
        absent = exc.status_code in NO_SCHEDULE_STATUS
        if absent:
            checks.mark_unscheduled(profile.name, workspace_id, item_id, now)
        return None, PollBreak(), absent


def fs_command() -> list[str]:
    """How to run `fs` again from inside the screen: this very install, never
    an `fs` found on `PATH`. A sign-in started from a screen stores a token,
    so it runs the code that drew the screen and nothing else."""
    return own_fs()


#: This install of `fs`, run by this interpreter.
OWN_FS = "from fabricsensei.cli import app; app()"


def own_fs() -> list[str]:
    """This very install of `fs`: this interpreter and its own package. A
    write (`fs params --set`) never runs an `fs` found on `PATH` (#149).
    `-I` keeps the working directory, `PYTHONPATH` and the user site off
    `sys.path`: a `fabricsensei/` folder where the person stands is never
    imported in place of the installed package."""
    return [sys.executable, "-I", "-c", OWN_FS]


def pause_word(pause: PollBreak) -> str:
    """A poll break in the words the hint line uses."""
    if pause.auth_required:
        return "sign-in needed"
    if pause.throttled_for is not None:
        return "throttled"
    return "call budget spent"


def poll_word(paused: Mapping[str, str], names: Sequence[str]) -> str:
    """The poll state of these clients for the scope line: the worst one wins."""
    words = [
        BUDGET if paused[name] == "call budget spent" else paused[name]
        for name in names
        if name in paused
    ]
    return min(words, key=lambda w: POLL_RANK.get(w, 0), default=LIVE)


def load_snapshot(profiles: Sequence[Profile], estate: radar.Estate) -> radar.Estate:
    """The whole estate as this machine last saw it. Zero tenant calls."""
    for ci, profile in enumerate(profiles):
        for wi, space in enumerate(estate.clients[ci].spaces):
            loaded, _ = load_space(profile, space, cached_only=True)
            estate = estate.with_space(ci, wi, loaded)
    return estate


def room(profile: Profile) -> tuple[int, datetime]:
    """Calls this profile may still spend in its window, less the floor, and
    when the window next frees a slot."""
    with estate_port.open_client(profile) as client:
        now = client.now()
        left = client.budget.remaining(now=now) - checks.FLOOR
        return max(0, left), client.budget.resumes_at(now=now)


Schedules = dict[str, Sequence[Any] | None]

#: (profile, workspace id, model id) of each schedule whose last read in a
#: check failed with no answer about the model. Kept for this process only.
_SCHEDULE_FAILED: set[tuple[str, str, str]] = set()


def cached_schedules(
    profile: Profile,
    space: radar.Space,
    none: set[tuple[str, str]] | frozenset[tuple[str, str]] = frozenset(),
) -> Schedules:
    """Each item's schedule as this machine last saw it. Zero tenant calls.

    An item in `none` answered "no schedule" lately: `[]`, which never fires
    and is not read again. `None` is a schedule this machine never saw.
    """
    out: Schedules = {}
    for m in space.items:
        item = m.row.item_id
        rows = load_schedule(
            profile, space.id, item, cached_only=True, item_type=m.row.type
        )
        out[item] = [] if rows is None and (space.id, item) in none else rows
    return out


def check_client(
    profile: Profile,
    client: radar.Client,
    now: datetime,
    *,
    full: bool,
) -> tuple[list[tuple[int, radar.Space]], PollBreak, dict[str, Schedules]]:
    """One tenant's check: every watched workspace, then the histories due.

    A check reads the lists, then only the models `checks.due` names. A full
    check reads every history the window can hold: the due ones first, the
    rest turning with each window (`checks.fit`). Each workspace asks the
    budget before its first call, so a check never starts a read it cannot
    finish. Then up to `checks.SCHEDULE_READS` schedules this machine never saw
    are read, so the next check knows when those models fire.

    The run items of a workspace are read after its models, inside `keep_for`:
    a check reads the ones that were running, whose schedule fired or whose
    history is not known. A full check that fits reads each one, and one that
    does not fit reads the ones a check reads. Their schedules share the
    `checks.SCHEDULE_READS` of the models: the models of every workspace go
    first, and a schedule whose last read failed goes last.
    """
    keep = keep_for(client)
    none = checks.unscheduled(profile.name, now)
    schedules = {
        space.id: cached_schedules(profile, space, none) for space in client.spaces
    }
    out: list[tuple[int, radar.Space]] = []
    for wi, space in enumerate(client.spaces):
        asked = checks.due(space, schedules[space.id], now)
        # The window is counted in model histories. The run items come after
        # them, and `keep` is what stops their reads.
        run_ids = {m.row.item_id for m in space.runs}
        due = [item for item in asked if item not in run_ids]
        due_runs = [item for item in asked if item in run_ids]
        left, resumes = room(profile)
        if left < checks.cost(1, 0):
            return out, PollBreak(budget_until=resumes), {}
        # Never listed: no models to name yet, so the read takes every history.
        ids: list[str] | None = due if space.checked is not None else None
        histories = left - checks.cost(1, 0)
        if full or ids is None:
            every = [m.row.item_id for m in space.models]
            size = len(every)
            if space.status == radar.UNCACHED:
                size = checks.UNSEEN_MODELS
            fits = size <= histories
            ids = None if fits else checks.fit(every, due, histories, now)
        elif len(due) > histories:
            ids = due[:histories]
        if ids is not None:
            # A check, or a full check too big for the window: the due run
            # items are still asked for, after the models.
            ids = [*ids, *due_runs]
        loaded, pause = load_space(
            profile,
            space,
            cached_only=False,
            fresh=True,
            histories=ids,
            keep=keep,
            first=due,
        )
        out.append((wi, loaded))
        if pause.any:
            return out, pause, {}
        if loaded is not space:
            schedules[space.id] = cached_schedules(profile, loaded, none)
    kinds = {
        (space.id, m.row.item_id): m.row.type for _, space in out for m in space.items
    }
    unseen = [
        (space.id, item)
        for _, space in out
        for item, rows in schedules[space.id].items()
        if rows is None
    ]
    # A model whose last read failed goes last, so ten that always fail never
    # keep the models after them from being asked. Of the rest, the models of
    # every workspace go before the run items.
    unseen.sort(
        key=lambda pair: (
            (profile.name, *pair) in _SCHEDULE_FAILED,
            job_type(kinds.get(pair, "")) is not None,
        )
    )
    stopped = PollBreak()
    for workspace_id, item in unseen[: checks.SCHEDULE_READS]:
        rows, pause, absent = read_schedule(
            profile, workspace_id, item, now, kinds.get((workspace_id, item), ""), keep
        )
        if pause.any:
            # The lists and histories stand; the schedules wait. A throttle
            # and a sign-in go back to the screen: it must hold the reads of
            # this client. A spent budget only ends the schedule reads.
            if pause.auth_required or pause.throttled_for is not None:
                stopped = pause
            break
        failed = (profile.name, workspace_id, item)
        if absent:
            rows = []
        if rows is None:
            _SCHEDULE_FAILED.add(failed)
        else:
            _SCHEDULE_FAILED.discard(failed)
        schedules[workspace_id][item] = rows
    return out, stopped, schedules


def read_running(
    profile: Profile, model: radar.Model, keep: int = 0
) -> tuple[RefreshHealth | None, PollBreak]:
    """One running item's history, read fresh. One call.

    A run item is read only while more than `keep` calls are left in the
    budget. One that was not read keeps the state it had.
    """
    if model.is_run:
        load = load_run_history(profile, model.row, keep=keep)
    else:
        load = load_history(
            profile, model.row.workspace_id, model.row.item_id, model=model.row.name
        )
    return load.health, load.pause


# -- drawing ------------------------------------------------------------


def glyph(model: radar.Model) -> Text:
    return Text(model.glyph, style=STATE_STYLE[model.state])


#: A pane row's leading glyph → its state colour. The glyph carries the state;
#: the colour only reinforces it (ADR 0003 §2).
_GLYPH_STYLE = {radar.GLYPH[state]: style for state, style in STATE_STYLE.items()}


def tint(value: Text) -> Text:
    """One pane value with its leading status glyph coloured, if it has one."""
    first = value.plain[:1]
    if first not in _GLYPH_STYLE or not _GLYPH_STYLE[first]:
        return value
    return Text.assemble(Text(first, style=_GLYPH_STYLE[first]), value[1:])


def head(
    estate: radar.Estate,
    scope: radar.Scope,
    poll: str = LIVE,
    *,
    line: int | None = None,
    tiny: bool = False,
) -> Text:
    """The mini frame for one scope: `fs · radar`, title, scope line, numbers.

    The scope line ends with the poll state (ADR 0004 §6). The scope name is
    cut to make room, so the state is never the part that is lost. `line`:
    the same frame as one line, for a narrow screen (#274), which names the
    scope as `client › workspace` (#303); `tiny`: two lines, under 60.
    """
    facts = estate.facts(scope)
    ci, wi = scope
    state = "dim" if poll in (LIVE, FICTIONAL) else WARN_AMBER
    # The words get the room the frame has: the box, or the narrow line.
    room = (HEAD_W if line is None else line) - 4
    title = Text(cut(facts.title, room), style=f"bold {TEAL}")
    tail = f" · {poll}"
    sub = Text(
        cut(facts.sub, room - len(tail)),
        style=TEAL if wi is not None else "dim",
    )
    sub.append(tail, style=state)
    return mini_frame(
        "fs · radar",
        title,
        sub,
        facts.kpis,
        SLOTS,
        bad_share=radar.failed_share(facts.items),
        empty=not facts.items,
        line=line,
        crumb=scope_crumb(estate, scope),
        note=Text.assemble((" · ", "dim"), (poll, state)),
        tiny=tiny,
    )


def scope_crumb(estate: radar.Estate, scope: radar.Scope) -> list[tuple[str, str]]:
    """The narrow frame's words for a scope (#303): `every client`, or the
    client, then `every workspace` or the workspace."""
    ci, wi = scope
    if ci is None:
        return [("every client", "bold")]
    client = estate.clients[ci]
    where = client.spaces[wi].name if wi is not None else "every workspace"
    return [
        (client.name, f"bold {TEAL}"),
        (where, "bold" if wi is not None else "dim"),
    ]


def hint_for(estate: radar.Estate, scope: radar.Scope) -> Text:
    """The one line under the view, for a scope with the cursor off the table."""
    out = Text("› ", style=TEAL)
    ci, wi = scope
    if ci is None:
        out.append("every client", style=f"bold {TEAL}")
        out.append(
            f"   {len(estate.clients)} clients · {estate.workspaces} workspaces",
            style="dim",
        )
        return out
    client = estate.clients[ci]
    if wi is None:
        out.append(client.name, style=f"bold {TEAL}")
        out.append(
            f"   {client.account} · {len(client.spaces)} workspaces", style="dim"
        )
        return out
    space = client.spaces[wi]
    out.append(f"{client.name}/{space.name}", style=f"bold {TEAL}")
    if space.status == radar.UNCACHED:
        out.append("   not checked yet · R checks it now", style="dim")
    elif space.status == radar.UNREADABLE:
        out.append(f"   ⚠ could not check: {space.error}", style=WARN_AMBER)
    else:
        out.append(
            f"   {len(space.items)} items · {space.reports} reports"
            " · ⏎ workspace card · → to walk the table",
            style="dim",
        )
    out.truncate(150, overflow="ellipsis")
    return out


def model_hint(model: radar.Model) -> Text:
    out = Text("› ", style=TEAL)
    out.append(
        f"{model.client}/{model.row.workspace}/{model.row.name}",
        style=f"bold {TEAL}",
    )
    out.append("   ⏎ details and actions", style="dim")
    if model.failed and model.health is not None and model.health.latest:
        error = model.health.latest.error
        # The failure text of a run item can name a URL or an id: both are cut.
        if model.is_run:
            reason = board.run_failure(error, short_failure)
        else:
            reason = board.model_failure(error)
        if reason:
            out.append(f" · {reason}", style=KPI_BAD)
    out.truncate(150, overflow="ellipsis")
    return out


# -- the table ----------------------------------------------------------

#: kind → (header, fixed width or None for the flexible one). The `type`
#: column holds one plain word for each item (ADR 0003 §4): no mark, no legend.
COLUMNS: dict[str, tuple[str, int | None]] = {
    "glyph": ("", 1),
    "item": ("item", None),
    "type": ("type", 9),
    "where": ("where", 26),
}
KINDS = tuple(COLUMNS)
#: A narrow table gives way in this order (#274): `where` shrinks to its
#: floor, then `type` goes, then `where`. The status glyph and the item name
#: always stay.
DROP = ("type", "where")
SHRINK = {"where": 14}


class ModelTable(layout.ClickTable, DataTable):
    """The models and the run items in scope, as one flat list. Click a
    header to sort, again to reverse."""

    BINDINGS = [
        Binding("left,h", "screen.to_scope", show=False),
        Binding("right,l", "screen.to_pane", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]
    DEFAULT_CSS = layout.table_css("ModelTable")

    def __init__(self) -> None:
        super().__init__(cursor_type="row", zebra_stripes=False, cell_padding=1)
        self.sort_col, self.reverse = 0, False
        self.rows_by_key: dict[str, radar.Model] = {}

    def shown(self) -> dict[str, int]:
        """The columns that fit the table's width, and their widths."""
        return layout.fit(
            {k: COLUMNS[k][1] for k in KINDS},
            self.size.width or 90,
            drop=DROP,
            shrink=SHRINK,
        )

    def widths(self) -> list[int]:
        return list(self.shown().values())

    def sort_key(self, kind: str, estate: radar.Estate) -> Callable[..., Any]:
        order = {client.name: n for n, client in enumerate(estate.clients)}
        if kind == "glyph":
            return lambda m: radar.RANK[m.state]
        if kind == "item":
            return lambda m: fold(m.row.name)
        if kind == "type":
            return lambda m: m.type_word
        return lambda m: (order.get(m.client, 0), fold(m.row.workspace))

    def cell(self, kind: str, model: radar.Model, width: int) -> Text:
        if kind == "glyph":
            return glyph(model)
        if kind == "item":
            return Text(cut(model.row.name, width), style="bold")
        if kind == "type":
            return Text(model.type_word, style="dim")
        return Text(cut(f"{model.client} › {model.row.workspace}", width), style="dim")

    def fill(
        self, estate: radar.Estate, scope: radar.Scope, keep: str | None = None
    ) -> None:
        rows = estate.default_order(estate.items_in(scope))
        rows.sort(key=self.sort_key(KINDS[self.sort_col], estate), reverse=self.reverse)
        self.clear(columns=True)
        shown = self.shown()
        for kind, width in shown.items():
            label = COLUMNS[kind][0]
            on = KINDS.index(kind) == self.sort_col
            arrow = (" ▼" if self.reverse else " ▲") if on else ""
            header = Text.assemble(
                (label, f"bold {TEAL}" if arrow else ""), (arrow, TEAL)
            )
            self.add_column(header, width=width, key=kind)
        self.rows_by_key = {}
        for model in rows:
            self.rows_by_key[model.key] = model
            self.add_row(
                *(self.cell(k, model, width) for k, width in shown.items()),
                key=model.key,
            )
        if keep and keep in self.rows_by_key:
            self.move_cursor(row=self.get_row_index(keep))

    def on_resize(self) -> None:
        if self.rows_by_key and self.columns and self.size.width:
            if [c.width for c in self.columns.values()] != self.widths():
                screen = self.screen
                if isinstance(screen, RadarScreen):
                    self.fill(screen.estate, screen.scope, self.current_key())

    def current_key(self) -> str | None:
        if not self.row_count:
            return None
        return self.coordinate_to_cell_key(self.cursor_coordinate).row_key.value


# -- the scope list -----------------------------------------------------


class ScopeList(layout.ClickList, Static, can_focus=True):
    """All clients, each client, each workspace. Moving filters the table."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("right,l", "screen.to_table", show=False),
        Binding("left,h", "screen.leave_list", show=False),
        # In Radar, `⏎` on a workspace opens its card (#149); else the table.
        Binding("enter", "enter", show=False),
    ]
    DEFAULT_CSS = "ScopeList { width: 30; height: auto; padding: 0 1 0 0; }"

    def __init__(self, scopes: list[radar.Scope], start: int = 0) -> None:
        super().__init__("", classes="-list")
        self.scopes = scopes
        self.s = start

    @property
    def scope(self) -> radar.Scope:
        return self.scopes[self.s]

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)  # has_focus settles after the event

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def rows(self) -> int:
        return len(self.scopes)

    def drill(self) -> None:
        self.action_enter()

    def action_enter(self) -> None:
        """`⏎`: the table. Radar puts a workspace's card in the pane in its
        place (#149); a screen that reuses this list (Logs) keeps the table."""
        screen = self.screen
        if isinstance(screen, RadarScreen):
            screen.action_scope_enter()
        else:
            screen.action_to_table()  # type: ignore[attr-defined]

    def action_move(self, step: int) -> None:
        at = self.next_row(step)
        if at == self.s:
            return  # narrow: the first or the last row, nothing changes
        self.s = at
        self.paint()
        self.call_after_refresh(self.keep_in_view)
        screen = self.screen
        if isinstance(screen, RadarScreen):
            screen.scope_changed()

    def paint(self) -> None:
        if not self.is_attached:
            return  # a paint queued by the blur that closed the screen
        screen = self.screen
        if not isinstance(screen, RadarScreen):
            return
        estate = screen.estate
        out = Text()
        width = self.room()
        for n, (ci, wi) in enumerate(self.scopes):
            if n:
                out.append("\n")
            label = scope_label(estate, ci, wi)
            if wi is not None:
                label = f"  {label}"
            label = self.fit_label(label, width)
            on = n == self.s
            if on and self.has_focus:
                out.append_text(pill(label, True, width))
            else:
                plain = MENU_FG if wi is None else "dim"
                style = f"bold {TEAL}" if on else plain
                out.append(f"  {label:<{width}}  ", style=style)
            bad = fail_mark(estate, (ci, wi))
            if bad.plain:
                out.append(" ")
                out.append_text(bad)
        self.update(out)


def scope_label(estate: radar.Estate, ci: int | None, wi: int | None) -> str:
    """The words of one scope in the list: a client, or one of its workspaces."""
    if ci is None:
        return "All clients"
    if wi is None:
        return estate.clients[ci].name
    return estate.clients[ci].spaces[wi].name


def fail_mark(estate: radar.Estate, scope: radar.Scope) -> Text:
    """`✗N` after a scope with N failed items; nothing when none failed."""
    bad = radar.failed(estate.items_in(scope))
    return Text(f"✗{bad}" if bad else "", style=STATE_STYLE[radar.FAIL])


# -- the pane -----------------------------------------------------------


#: A blank action row: it holds a place and cannot be picked.
BLANK = ("", "", writes.IDLE)


def actions_for(model: radar.Model) -> list[tuple[str, str, str]]:
    """(label, command, kind): what `fs` can do for this one item, as
    `ACTION_ROWS` pinned rows.

    The reads first: a run item gets only what exists for one, the portal
    link and its copy (`fs blip <client>/<name>` names a model, and a run item
    has no report). Blank rows fill the reads to `READ_ROWS`. Then the four
    write rows of #146 (`radar_writes.write_rows`), the two of #149
    (`radar_space.item_rows`) and the two of #154 (`radar_forms.item_rows`),
    the same for every item, so they never move.
    A row of kind `IDLE` cannot be picked.
    """
    path = f"{model.client}/{model.row.workspace}/{model.row.name}"
    reads = [("Open in portal", "o", "open")]
    if model.reports and not model.is_run:
        reads.append(("Open report", "O", "report"))
    reads.append(("Copy link", "c", "copy"))
    tail = [("Back", "esc", "back")]
    if not model.is_run:
        reads.append(("Status", f"fs blip {model.client}/{model.row.name}", "status"))
        tail.insert(0, ("Details as JSON", f"fs show {path} --json", "show"))
    rows = [
        *reads,
        *[BLANK] * (READ_ROWS - len(reads)),
        *writes.write_rows(model),
        *space_ui.item_rows(model),
        *forms.item_rows(model),
        *tail,
    ]
    return rows + [BLANK] * (ACTION_ROWS - len(rows))


def show_line(model: radar.Model) -> str:
    """The `fs show` line the hint gives for this item, quoted for a shell.

    `--type` is always there: a model and a run item can share a name in one
    workspace, and the line must find this one item (#103)."""
    path = f"{model.client}/{model.row.workspace}/{model.row.name}"
    return shlex.join(["fs", "show", path, "--type", model.type_word, "--json"])


def card_actions(card: space_ui.Card) -> list[tuple[str, str, str]]:
    """The workspace card's seven rows (`Change access` of #154 above `Copy
    link`), padded to `ACTION_ROWS`: its result line sits where an item's
    does."""
    rows = forms.card_rows(space_ui.card_rows(card), card.scope)
    return rows + [BLANK] * (ACTION_ROWS - len(rows))


def offered(model: radar.Model) -> set[str]:
    """The kinds of the rows a person can pick for this item."""
    return {kind for _, _, kind in actions_for(model) if writes.pickable(kind)}


class FocusView(Static, can_focus=True):
    """One item: its pinned rows, then its actions."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("enter", "run", show=False),
        Binding("o", "do('open')", show=False),
        Binding("O", "do('report')", show=False),
        Binding("c", "do('copy')", show=False),
        Binding("left,h", "screen.leave_pane", show=False),
    ]
    DEFAULT_CSS = "FocusView { height: auto; padding: 0 1; }"

    def __init__(self) -> None:
        super().__init__("")
        self.model: radar.Model | None = None
        #: The workspace card (#149), shown in place of an item.
        self.card: space_ui.Card | None = None
        self.schedule: Sequence[Any] | None = None
        self.pending = False
        self.k = 0
        #: The width the last paint drew the actions for (`None`: not yet).
        self.painted_w: int | None = None

    def show(
        self,
        model: radar.Model | None,
        *,
        schedule: Sequence[Any] | None = None,
        pending: bool = False,
    ) -> None:
        if model is None or self.model is None or model.key != self.model.key:
            self.k = 0
        self.model, self.schedule, self.pending = model, schedule, pending
        self.card = None
        self.paint()

    def show_card(self, card: space_ui.Card) -> None:
        """The workspace card in place of an item (#149)."""
        if self.card is None or card.key != self.card.key:
            self.k = 0
        self.model, self.card = None, card
        self.paint()

    def acts(self) -> list[tuple[str, str, str]]:
        """The rows of the action list: the item's, or the card's."""
        if self.model is not None:
            return actions_for(self.model)
        if self.card is not None:
            return card_actions(self.card)
        return []

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def on_resize(self, event: events.Resize) -> None:
        """The pane gets another width with no new data: a medium or narrow
        screen shows it, at its open width, when it takes the keys. A paint
        before that layout drew the actions for the old width (no command
        column), so the pane paints again at the width it has now."""
        if self.painted_w is not None and self.content_size.width != self.painted_w:
            self.paint()

    def action_move(self, step: int) -> None:
        acts = self.acts()
        if not acts:
            return
        rows = [n for n, act in enumerate(acts) if writes.pickable(act[2])]
        first = bool(rows) and self.k <= rows[0]
        if layout.goes_up(self, step, first):
            self.screen.action_leave_pane()  # type: ignore[attr-defined]
            return
        # A blank row, or a write row with nothing to do, is skipped.
        # Narrow, the cursor stops on the first and the last row (#303).
        at = self.k
        for _ in acts:
            at = layout.step(self, at, step, len(acts))
            if writes.pickable(acts[at][2]):
                self.k = at
                break
        layout.arrived(self, bool(rows) and self.k <= rows[0])
        self.paint()
        self.echo()

    def snap(self) -> None:
        """Keep the cursor on a row that can be picked: a row that went dim
        under it (a run that ended) hands it to the next one."""
        acts = self.acts()
        for _ in acts:
            if writes.pickable(acts[self.k % len(acts)][2]):
                break
            self.k = (self.k + 1) % len(acts)

    def echo(self) -> None:
        """The hint line says the picked row and its whole command: the pane
        drops a command that does not fit its 44 columns."""
        screen = self.screen
        acts = self.acts()
        if not acts or not isinstance(screen, RadarScreen):
            return
        label, command, _ = acts[self.k]
        back = "the list" if self.model is None else "the table"
        out = Text.assemble(("› ", TEAL), (label, f"bold {TEAL}"))
        out.append(f"   {command}", style=TEAL)
        out.append(f"   ⏎ run · esc back to {back}", style="dim")
        screen.say(out)

    def action_run(self) -> None:
        acts = self.acts()
        if acts:
            kind = acts[self.k][2]
            if writes.pickable(kind):
                self.action_do(kind)

    def on_key(self, event: events.Key) -> None:
        """While a confirm, a plan, the model picker, a v0.7 form or `Why it
        failed` is open, every key is theirs: no binding of the pane, the
        screen or the app runs."""
        screen = self.screen
        if not isinstance(screen, RadarScreen):
            return
        if screen.confirm is not None or screen.box is not None:
            event.stop()
            event.prevent_default()
            screen.confirm_key(event.key, event.character)
        elif screen.picker is not None:
            event.stop()
            event.prevent_default()
            screen.picker_key(event.key)
        elif screen.form is not None or screen.access is not None:
            event.stop()
            event.prevent_default()
            screen.form_key(event.key, event.character)
        elif screen.why_for is not None:
            event.stop()
            event.prevent_default()
            if event.key in ("escape", "enter", "left", "h"):
                screen.close_why()

    def action_do(self, kind: str) -> None:
        screen = self.screen
        if not isinstance(screen, RadarScreen):
            return
        if self.model is not None:
            screen.act(self.model, kind)
        elif self.card is not None:
            screen.act_card(self.card, kind)

    def detail(self) -> board.ItemDetail | None:
        """The fact rows: `radar.item_detail`, the builder `fs show` prints
        too (#103)."""
        if self.model is None:
            return None
        now = datetime.now().astimezone()
        return radar.item_detail(
            self.model, self.schedule, now, shorten=short_failure
        )

    def paint(self) -> None:
        model, detail = self.model, self.detail()
        if model is None and self.card is not None:
            self.paint_card(self.card)
            return
        if model is None or detail is None:
            self.update(Text("move to an item to see it here", style="dim"))
            return
        self.snap()
        # The label column is pinned and the value column takes what is left, so
        # a long value is cut with `…` and never squeezes a label to `st…`.
        facts = Table.grid(padding=(0, 2), expand=True)
        facts.add_column(style="dim", min_width=9, max_width=9, no_wrap=True)
        facts.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        for label, value in detail.lines:
            if label in (LABEL_NEXT, LABEL_NEXT_RUN) and self.pending:
                value = Text(GLYPH_RUNNING, style="dim")
            facts.add_row(label, tint(value))
        # Blank rows hold the place of the rows a run item does not have, so
        # the actions sit on one row for a model and for a run item.
        for _ in range(PANE_ROWS - len(detail.lines)):
            facts.add_row(Text(), Text())
        self.painted_w = self.content_size.width
        width = self.painted_w or PANE_TEXT_W
        title, below = self.below(model, width)
        kind = "semantic model" if not model.is_run else model.type_word
        self.update(
            Group(
                Text.assemble(
                    glyph(model),
                    " ",
                    (model.row.name, f"bold {TEAL}"),
                    no_wrap=True,
                    overflow="ellipsis",
                ),
                Text(
                    f"{kind} · {model.client} / {model.row.workspace}",
                    style="dim",
                    no_wrap=True,
                    overflow="ellipsis",
                ),
                Text(),
                facts,
                Text(),
                title if isinstance(title, Text) else Text(title, style="dim"),
                *below,
            )
        )

    def paint_card(self, card: space_ui.Card) -> None:
        """The workspace card (#149): its eight facts where an item has its
        facts, then its actions, or its plan, in the same rows."""
        self.snap()
        facts = Table.grid(padding=(0, 2), expand=True)
        facts.add_column(style="dim", min_width=9, max_width=9, no_wrap=True)
        facts.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        for label, value in space_ui.card_facts(card):
            facts.add_row(label, value)
        for _ in range(PANE_ROWS - len(space_ui.FACT_LABELS)):
            facts.add_row(Text(), Text())
        self.painted_w = self.content_size.width
        width = self.painted_w or PANE_TEXT_W
        title, below = self.below_card(card, width)
        self.update(
            Group(
                Text(card.name, style=f"bold {TEAL}", no_wrap=True,
                     overflow="ellipsis"),
                Text(f"workspace · {card.client}", style="dim", no_wrap=True,
                     overflow="ellipsis"),
                Text(),
                facts,
                Text(),
                title if isinstance(title, Text) else Text(title, style="dim"),
                *below,
            )
        )  # fmt: skip

    def below_card(
        self, card: space_ui.Card, width: int
    ) -> tuple[str | Text, list[Any]]:
        """Under the card's facts: its actions and the result line, or in
        their place the plan of a write, in the same rows."""
        screen = self.screen
        result: Text | None = None
        if isinstance(screen, RadarScreen):
            box = screen.box
            if box is not None and box.key_of == card.key:
                return space_ui.box_head(box), [space_ui.box_view(box, width)]
            result = screen.results.get(card.key)
            # The access picker of #154, then the confirm of its one change.
            confirm, access = screen.confirm, screen.access
            if confirm is not None and confirm.key_of == card.key:
                return "confirm", [writes.confirm_view(confirm, width)]
            if access is not None and access.key_of == card.key:
                view = forms.picker_view(access, width, result)
                return "change access", [view]
        rows: list[Any] = []
        for n, (label, command, kind) in enumerate(card_actions(card)):
            on = n == self.k and self.has_focus
            rows.append(writes.action_line(label, command, kind, on, width))
        rows.append(result.copy() if result is not None else Text())
        return "actions", rows

    def below(self, model: radar.Model, width: int) -> tuple[str, list[Any]]:
        """What sits under the facts: the action list and the result line of
        the last write, or in its place `Why it failed`, the model picker of
        a rebind, or the confirm."""
        screen = self.screen
        result: Text | None = None
        if isinstance(screen, RadarScreen):
            confirm = screen.confirm
            if confirm is not None and confirm.key_of == model.key:
                return "confirm", [writes.confirm_view(confirm, width)]
            picker = screen.picker
            if picker is not None and picker.key_of == model.key:
                head = space_ui.PICK_HEAD.format(report=picker.report.name)
                return cut(head, width), [space_ui.picker_view(picker, width)]
            form = screen.form
            if form is not None and form.key_of == model.key:
                return "change schedule", [forms.schedule_view(form, width)]
            found = writes.explain(model) if screen.why_for == model.key else None
            if found is not None:
                return "why it failed", [writes.why_view(found, width)]
            result = screen.results.get(model.key)
        rows: list[Any] = []
        for n, (label, command, kind) in enumerate(actions_for(model)):
            on = n == self.k and self.has_focus
            rows.append(writes.action_line(label, command, kind, on, width))
        rows.append(result.copy() if result is not None else Text())
        return "actions", rows


# -- the screen ---------------------------------------------------------


class RadarScreen(layout.Reflow):
    """Left: frame + scopes. Middle: the table. Right: the model. A narrower
    terminal folds them by the width rule (`layout`)."""

    DEFAULT_CSS = layout.screen_css("RadarScreen", "r")
    PREFIX = "r"
    KEY_PARTS = KEY_PARTS
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("s", "next_sort", show=False),
        Binding("r", "reverse", show=False),
        Binding("R", "check", show=False),
    ]

    def __init__(
        self,
        profiles: Sequence[Profile],
        target: WatchScope | None = None,
        *,
        fresh: bool = False,
        snapshot: bool = True,
        interval: int | None = None,
        clock: Callable[[], datetime] | None = None,
        fictional: bool = False,
        repos: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        #: The fictional fleet (`core/demo.py`): no profile, so no read.
        self.fictional = fictional
        #: The repo map of `profiles.yml` (folder → client): the local repo
        #: the workspace card deploys from (#149).
        self.repos: Mapping[str, str] = dict(repos or {})
        self.profiles = [] if fictional else list(profiles)
        self.target = target or WatchScope()
        self.fresh = fresh
        #: Off in tests that hand the screen a ready estate.
        self.snapshot = snapshot and not fictional
        #: The one speed (ADR 0004 §6), and when each client's next check is due.
        self.every = checks.interval(interval)
        self.now = clock or (lambda: datetime.now(UTC))
        self.due: dict[str, datetime] = {}
        #: When each running model was last read, by model key.
        self.running_read: dict[str, datetime] = {}
        self.estate = skeleton(self.profiles)
        self.schedules: dict[str, Sequence[Any] | None] = {}
        if fictional:
            self.estate, self.schedules = fictional_fleet(self.now())
        #: The pane's writes (#146): the confirm that is open, the queue its
        #: worker waits on, the item whose `Why it failed` is open, the item a
        #: write runs for (one at a time), and each item's last result line.
        self.confirm: writes.Confirm | None = None
        self._answer: writes.Answer | None = None
        self.why_for: str | None = None
        self.writing = ""
        self.results: dict[str, Text] = {}
        #: The v0.6 writes (#149): the open plan of a workspace write, and the
        #: open model picker of a rebind.
        self.box: space_ui.Box | None = None
        self.picker: space_ui.Picker | None = None
        #: The v0.7 forms (#154): the schedule form of one item, and the
        #: access picker of the open workspace card. One at a time.
        self.form: forms.ScheduleForm | None = None
        self.access: forms.AccessForm | None = None
        #: The item whose schedule change is running: read again when done.
        self._reread: radar.Model | None = None
        self._schedule_timer: Any = None
        #: The item the cursor rests on when the screen opens, and whether the
        #: person asked for more since: moved the cursor, or opened the pane.
        #: Until then that item's schedule comes from the snapshot only, so an
        #: open sends no call (#184, ADR 0004 §6).
        self._opened_on: str | None = None
        self._asked = False
        #: What the screen is reading right now: "snapshot", "check" or "".
        #: One read at a time — a thread worker cannot be stopped mid-loop, so a
        #: second `R` would run a second full read beside the first.
        self.busy = ""
        #: Clients whose last read hit a poll break, and why. Their schedules
        #: are not read live until a check clears them.
        self.paused: dict[str, str] = {}
        #: Until when a throttle holds every read of a client: the wait the
        #: tenant named, counted from the read it ended. In memory only. Each
        #: read opens its own REST client, so the screen holds the deadline.
        self.throttled: dict[str, datetime] = {}
        start = radar.ALL
        if self.target.client:
            start = self.estate.find(self.target.client, self.target.workspace or "")
        scopes = self.estate.scopes()
        self._start = scopes.index(start) if start in scopes else 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="r-body"):
            with Vertical(id="r-left"):
                yield Static("", id="r-headbox")
                yield ScopeList(self.estate.scopes(), self._start)
            with Vertical(id="r-mid"):
                yield ModelTable()
            with Vertical(id="r-pane"):
                yield FocusView()
        yield Static("", id="r-hint")
        yield Static(Text(KEYS, style="dim"), id="r-foot")

    def reflowed(self) -> None:
        self._paint_head()
        self.query_one(ScopeList).paint()

    def on_mount(self) -> None:
        # Pad the frame to its tallest scope once: the list under it then sits
        # on one row all session, whatever the scope (ADR 0003 §2).
        self._head_h = max(
            len(head(self.estate, s).split("\n")) for s in self.estate.scopes()
        )
        self._redraw()
        self.query_one(ModelTable).focus()
        if self.snapshot:
            self.busy = "snapshot"
            self.say(Text("› reading the last snapshot …", style="dim"))
            self.run_worker(self._read_snapshot, thread=True, group="radar-load")
            self.set_interval(TICK, self._tick)

    # -- state ----------------------------------------------------------

    @property
    def scope(self) -> radar.Scope:
        return self.query_one(ScopeList).scope

    def set_estate(self, estate: radar.Estate) -> None:
        self.estate = estate
        self._redraw()

    def _redraw(self) -> None:
        table = self.query_one(ModelTable)
        table.fill(self.estate, self.scope, table.current_key())
        self._paint_head()
        self.query_one(ScopeList).paint()
        self._show_current()

    def _paint_head(self) -> None:
        ci, _ = self.scope
        names = [c.name for c in self.estate.clients]
        if ci is not None:
            names = [names[ci]]
        poll = FICTIONAL if self.fictional else poll_word(self.paused, names)
        if self.narrow:
            # The frame's words on one row, the slots, the meter, no mark
            # (#274). Its height is the width's alone: nothing under it moves.
            text = head(self.estate, self.scope, poll, line=self.line, tiny=self.tiny)
        else:
            text = head(self.estate, self.scope, poll)
            text.append("\n" * (self._head_h - len(text.split("\n"))))
        self.query_one("#r-headbox", Static).update(text)

    def _show_current(self) -> None:
        table = self.query_one(ModelTable)
        key = table.current_key()
        model = table.rows_by_key.get(key) if key else None
        pane = self.query_one(FocusView)
        if pane.card is not None and pane.model is None:
            # The card stays: new data never swaps it for an item (#149).
            pane.paint()
            return
        if model is None:
            pane.show(None)
            if not table.has_focus or not table.row_count:
                self.say(self._empty_hint())
            return
        self._show_model(model)

    def _empty_hint(self) -> Text:
        space = self.estate.space(self.scope)
        if space is None and not self.estate.items_in(self.scope):
            return Text("› no items in this scope", style="dim")
        return hint_for(self.estate, self.scope)

    def _show_model(self, model: radar.Model) -> None:
        if self.confirm is not None and self.confirm.key_of != model.key:
            self._hand(None)  # a confirm is for one item only
        if self.box is not None:
            self._hand(None)  # a workspace plan closes with its card
        if self.picker is not None and self.picker.key_of != model.key:
            self.picker = None
        if self.form is not None and self.form.key_of != model.key:
            self.form = None  # a schedule form is for one item only
        self.access = None  # the access picker closes with its card
        if self.why_for is not None and self.why_for != model.key:
            self.why_for = None
        if self._opened_on is None:
            self._opened_on = model.key
        elif model.key != self._opened_on:
            self._asked = True
        pane = self.query_one(FocusView)
        if model.key in self.schedules:
            pane.show(model, schedule=self.schedules[model.key])
        else:
            pane.show(model, pending=True)
            self._want_schedule(model)
        if self.query_one(ModelTable).has_focus:
            self.say(model_hint(model))

    def say(self, text: Text) -> None:
        self.query_one("#r-hint", Static).update(text)

    def profile(self, name: str) -> Profile | None:
        return next((p for p in self.profiles if p.name == name), None)

    # -- reads ----------------------------------------------------------

    def _hold(self, name: str, pause: PollBreak) -> None:
        """Keep the deadline of a throttle: no read of `name` starts before it."""
        if pause.throttled_for is None:
            return
        wait = min(timedelta(seconds=max(0.0, pause.throttled_for)), THROTTLE_CAP)
        self.throttled[name] = self.now() + wait

    def _held(self, name: str) -> bool:
        """Whether a throttle still holds the reads of this client."""
        until = self.throttled.get(name)
        return until is not None and self.now() < until

    def _read_snapshot(self) -> None:
        estate = load_snapshot(self.profiles, self.estate)
        last = {p.name: checks.last(p.name, checks.CHECK) for p in self.profiles}
        self.app.call_from_thread(self._snapshot_done, estate, last)

    def _snapshot_done(
        self, estate: radar.Estate, last: Mapping[str, datetime | None] | None = None
    ) -> None:
        self.busy = ""
        names = [client.name for client in estate.clients]
        self.due = checks.schedule(names, last or {}, self.now(), self.every)
        self.set_estate(estate)
        self._focus_target()
        missing = [
            (ci, wi)
            for ci, client in enumerate(estate.clients)
            for wi, space in enumerate(client.spaces)
            if space.needs_read
        ]
        if missing:
            # A client read end to end on open has had its full check.
            whole = [
                client.name
                for ci, client in enumerate(estate.clients)
                if client.spaces
                and all((ci, wi) in missing for wi in range(len(client.spaces)))
            ]
            self._check(missing, fresh=self.fresh, full=whole)
        else:
            self._show_current()

    def _check(
        self,
        which: list[tuple[int, int]],
        *,
        fresh: bool,
        full: Sequence[str] = (),
        again: bool = False,
    ) -> None:
        """Read these workspaces whole. `full` names the clients read end to
        end, which counts as their full check (ADR 0004 §6). `again` is `R`:
        each workspace that reads drops its stored "no schedule" answers."""
        if self.busy:
            word = {
                "check": "checking",
                "running": "reading a running model",
            }.get(self.busy, "reading the snapshot")
            self.say(Text(f"› already {word} · one read at a time", style="dim"))
            return
        self.busy = "check"
        self.say(Text(f"› checking {len(which)} workspaces …", style=TEAL))
        self.run_worker(
            lambda: self._read_live(which, fresh=fresh, full=full, again=again),
            thread=True,
            group="radar-check",
        )

    def _read_live(
        self,
        which: list[tuple[int, int]],
        *,
        fresh: bool,
        full: Sequence[str] = (),
        again: bool = False,
    ) -> None:
        """Read each workspace from the tenant, one tenant at a time.

        A poll break — a sign-in needed, a throttle, a spent budget — stops the
        rest of that tenant's reads in this check, never the other tenants'.
        """
        stopped: dict[str, str] = {}
        checked: set[str] = set()
        for ci, wi in which:
            client = self.estate.clients[ci]
            if client.name in stopped:
                continue
            if self._held(client.name):
                # The tenant named a wait that is not over: no call, also on `R`.
                stopped[client.name] = THROTTLED
                continue
            profile = self.profile(client.name)
            if profile is None:
                continue
            was = client.spaces[wi]
            space, pause = load_space(
                profile, was, cached_only=False, fresh=fresh, keep=keep_for(client)
            )
            # Only a workspace that read: a failed `R` keeps what was stored.
            read = space is not was and space.status == radar.LOADED
            forget = again and read and not pause.any
            if forget:
                checks.forget_unscheduled(client.name, space.id)
            self.app.call_from_thread(self._space_done, ci, wi, space, forget)
            checked.add(client.name)
            if pause.any:
                stopped[client.name] = pause_word(pause)
                self._hold(client.name, pause)
        ended = self.now()
        for name in (set(full) & checked) - set(stopped):
            checks.record(name, checks.FULL, ended)
        self.app.call_from_thread(self._check_done, stopped, checked)

    def _space_done(
        self, ci: int, wi: int, space: radar.Space, forget: bool = False
    ) -> None:
        """`forget` is an `R` that read this workspace: each "no schedule" the
        screen holds for it goes, so the pane and the next check ask again. A
        schedule added since that answer would otherwise stay hidden for
        `checks.NO_SCHEDULE_FOR`."""
        if forget:
            prefix = f"{self.estate.clients[ci].name}/{space.id}/"
            for key in [
                key
                for key, rows in self.schedules.items()
                if rows is None and key.startswith(prefix)
            ]:
                del self.schedules[key]
        self.set_estate(self.estate.with_space(ci, wi, space))

    def _check_done(self, stopped: dict[str, str], checked: set[str]) -> None:
        self.busy = ""
        for name in checked - set(stopped):
            self.paused.pop(name, None)
        self.paused.update(stopped)
        self._paint_head()
        if stopped:
            names = ", ".join(f"{name}: {why}" for name, why in stopped.items())
            self.say(Text(f"› ⚠ stopped · {names}", style=WARN_AMBER))
            return
        clock = datetime.now().astimezone().strftime("%H:%M")
        self.say(Text.assemble(("› checked ", TEAL), (clock, f"bold {TEAL}")))

    # -- the one speed (ADR 0004 §6) ------------------------------------

    def _tick(self) -> None:
        """Start what is due: a running item first, then a client's check.

        One read at a time, as with `R`. A running model or run item is one
        call, so it goes first; a client's check waits for the next tick.
        """
        if self.busy:
            return
        now = self.now()
        running = [
            model
            for model in self.estate.items
            if model.state == radar.RUNNING
            and model.client not in self.paused
            and not self._held(model.client)
            and self.profile(model.client) is not None
            and now - self.running_read.get(model.key, now - checks.RUNNING_EVERY)
            >= checks.RUNNING_EVERY
        ]
        if running:
            self.busy = "running"
            for model in running:
                self.running_read[model.key] = now
            self.run_worker(
                lambda: self._read_running(running), thread=True, group="radar-run"
            )
            return
        for name, when in sorted(self.due.items(), key=lambda pair: pair[1]):
            if when > now:
                return
            if self._held(name):
                continue  # throttled: its check waits for the deadline
            ci = next(
                (n for n, c in enumerate(self.estate.clients) if c.name == name), None
            )
            profile = self.profile(name)
            if ci is None or profile is None:
                self.due.pop(name)
                continue
            self.due = checks.catch_up(self.due, name, now, self.every)
            self.due[name] = checks.next_slot(name, self.due, now, self.every)
            full = checks.full_due(checks.last(name, checks.FULL), now)
            self.busy = "check"
            word = "full check" if full else "checking"
            self.say(Text(f"› {word} · {name} …", style="dim"))
            self.run_worker(
                partial(self._read_client, profile, ci, now, full=full),
                thread=True,
                group="radar-check",
            )
            return

    def _read_running(self, models: Sequence[radar.Model]) -> None:
        for model in models:
            profile = self.profile(model.client)
            if profile is None:
                continue
            client = next(c for c in self.estate.clients if c.name == model.client)
            health, pause = read_running(profile, model, keep_for(client))
            self.app.call_from_thread(self._running_done, model, health, pause)
            if pause.any:
                break
        self.app.call_from_thread(self._idle)

    def _running_done(
        self, model: radar.Model, health: RefreshHealth | None, pause: PollBreak
    ) -> None:
        if pause.any:
            self.paused[model.client] = pause_word(pause)
            self._hold(model.client, pause)
            self._paint_head()
            return
        if health is None:
            # A history that would not read this minute. The model is still
            # running as far as anyone knows, so it stays in the 60 s loop.
            return
        self.set_estate(self.estate.with_health(model.key, health))

    def _idle(self) -> None:
        self.busy = ""

    def _read_client(
        self, profile: Profile, ci: int, now: datetime, *, full: bool
    ) -> None:
        client = self.estate.clients[ci]
        spaces, pause, schedules = check_client(profile, client, now, full=full)
        for wi, space in spaces:
            self.app.call_from_thread(self._space_done, ci, wi, space)
        if not pause.any:
            checks.record(client.name, checks.FULL if full else checks.CHECK, now)
        self.app.call_from_thread(
            self._client_done, client.name, pause, schedules
        )

    def _client_done(
        self, name: str, pause: PollBreak, schedules: Mapping[str, Schedules]
    ) -> None:
        self.busy = ""
        for workspace_id, rows in schedules.items():
            for item_id, schedule in rows.items():
                # Only a real answer. `None` leaves the pane its own read, and
                # `[]` is "no schedule we can read", which the pane must never
                # show as `○ schedule off`.
                if schedule:
                    self.schedules[f"{name}/{workspace_id}/{item_id}"] = schedule
        if pause.any:
            self.paused[name] = pause_word(pause)
            self._hold(name, pause)
            why = pause_word(pause)
            self.say(Text(f"› ⚠ stopped · {name}: {why}", style=WARN_AMBER))
        else:
            self.paused.pop(name, None)
            clock = datetime.now().astimezone().strftime("%H:%M")
            self.say(
                Text.assemble(
                    ("› checked ", TEAL), (f"{name} {clock}", f"bold {TEAL}")
                )
            )
        self._paint_head()

    def _want_schedule(self, model: radar.Model) -> None:
        if self._schedule_timer is not None:
            self._schedule_timer.stop()
        # The item the screen opened on reads the snapshot only, until the
        # person moves or opens the pane: an open sends no call (#184).
        live = self._asked or model.key != self._opened_on
        self._schedule_timer = self.set_timer(
            SCHEDULE_DELAY, lambda: self._start_schedule(model, live)
        )

    def _start_schedule(self, model: radar.Model, live: bool = True) -> None:
        profile = self.profile(model.client)
        if profile is None:
            return
        self.run_worker(
            lambda: self._read_schedule(profile, model, live),
            thread=True,
            group="radar-schedule",
            exclusive=True,
        )

    def _read_schedule(
        self, profile: Profile, model: radar.Model, live: bool = True
    ) -> None:
        """The snapshot first; the tenant only when this machine has none,
        and only when `live`: not for the item the screen opened on.

        A client paused by its last read is not asked again from here: a cursor
        resting on forty models would otherwise be forty refused calls.

        A model that answered "no schedule" lately is not asked again either,
        the same rule a check keeps (`checks.NO_SCHEDULE_FOR`). The cursor
        rests on the first row when the screen opens, so without this every
        open would spend one call on a `404` the last check already had.
        """
        row = model.row
        rows = load_schedule(
            profile, row.workspace_id, row.item_id, cached_only=True, item_type=row.type
        )
        pause = PollBreak()
        now = self.now()
        if (
            rows is None
            and live
            and model.client not in self.paused
            and not self._held(model.client)
            and (row.workspace_id, row.item_id)
            not in checks.unscheduled(profile.name, now)
        ):
            client = next(c for c in self.estate.clients if c.name == model.client)
            rows, pause, _ = read_schedule(
                profile, row.workspace_id, row.item_id, now, row.type, keep_for(client)
            )
        self.app.call_from_thread(self._schedule_done, model, rows, pause, live)

    def _schedule_done(
        self,
        model: radar.Model,
        rows: Sequence[Any] | None,
        pause: PollBreak,
        live: bool = True,
    ) -> None:
        if rows is None and not live:
            # The snapshot has no schedule for the item the screen opened on:
            # it reads `⚠ unknown`, and is not kept, so a move or `⏎` reads it.
            pane = self.query_one(FocusView)
            if pane.model is not None and pane.model.key == model.key:
                pane.show(pane.model, schedule=None)
            return
        if pause.any:
            # Not remembered: after a sign-in, the next rest reads it again.
            self.paused[model.client] = pause_word(pause)
            self._hold(model.client, pause)
            self.say(
                Text(
                    f"› ⚠ {model.client}: {pause_word(pause)} · next unknown",
                    style=WARN_AMBER,
                )
            )
        elif model.client not in self.paused or rows is not None:
            self.schedules[model.key] = rows
        pane = self.query_one(FocusView)
        if pane.model is not None and pane.model.key == model.key:
            pane.show(pane.model, schedule=rows)

    def _focus_target(self) -> None:
        """Put the cursor on the model a `client/workspace/item` argument names."""
        if not self.target.item:
            return
        table = self.query_one(ModelTable)
        for key, model in table.rows_by_key.items():
            if fold(model.row.name) == fold(self.target.item):
                # The named item is the one the screen opens on: no call for it
                # until the person asks (#184).
                if not self._asked:
                    self._opened_on = key
                table.move_cursor(row=table.get_row_index(key))
                return

    # -- events ---------------------------------------------------------

    def scope_changed(self) -> None:
        self._hand(None)
        self.why_for = None
        self.picker = None
        self.form, self.access = None, None
        self.query_one(ModelTable).fill(self.estate, self.scope)
        self._paint_head()
        self.query_one(FocusView).show(None)
        self.say(self._empty_hint())

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        table = self.query_one(ModelTable)
        pane = self.query_one(FocusView)
        if pane.card is not None and not table.has_focus:
            return  # a refill under the card: the card stays (#149)
        model = table.rows_by_key.get(event.row_key.value) if event.row_key else None
        if model is None or model.key != table.current_key():
            # A fill passes over other rows on its way to the cursor: a
            # resize refills the table (#274), and must not close a confirm.
            return
        self._show_model(model)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_to_pane()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        # By key: a narrow table shows fewer columns than it sorts by (#274).
        self._sort(KINDS.index(str(event.column_key.value)))

    # -- actions --------------------------------------------------------

    def act(self, model: radar.Model, kind: str) -> None:
        """Run one pane action: a read, a note, or a write through the gate.

        Only an action the pane offers for this item runs (`actions_for`): a
        key or a call for another one, or for a row with nothing to do, does
        nothing.
        """
        url = model.row.url
        # No proven page for this item type: the link is the workspace page,
        # and the hint says so in words, with no URL.
        workspace = url == board.portal_url(
            model.row.workspace_id, personal=model.row.personal
        )
        if kind not in offered(model):
            return
        shows = ("back", writes.WHY, space_ui.REBIND, forms.SCHEDULE)
        if self.fictional and kind not in shows:
            # An item of the fictional fleet has no page, no command and no
            # tenant to write to. `Why it failed` reads nothing: it shows, and
            # the model picker of a rebind shows too (#149). The schedule form
            # opens, and plans nothing (#154).
            self.say(Text("› fictional fleet · no link and no command", style="dim"))
        elif kind == "open":
            webbrowser.open(url)
            if workspace:
                self.say(Text("› opened the workspace in the portal", style=TEAL))
            else:
                self.say(Text.assemble(("› opened ", TEAL), (cut(url, 110), "dim")))
        elif kind == "copy":
            outcome = clipboard.copy(self.app, url)
            what = "the link of the workspace" if workspace else cut(url, 110)
            self.say(clipboard.line(outcome, what))
        elif kind == "report" and model.reports:
            link = model.reports[0].url
            webbrowser.open(link)
            self.say(Text.assemble(("› opened report ", TEAL), (cut(link, 100), "dim")))
        elif kind == "status":
            scope = f"{model.client}/{model.row.name}"
            try:
                with self.app.suspend():
                    subprocess.run([*fs_command(), "blip", scope], check=False)
                    input("\n  ⏎ back to Radar ")
            except (OSError, SuspendNotSupported) as exc:
                self.say(Text(f"› ⚠ could not run fs blip: {exc}", style=WARN_AMBER))
                return
            self.say(
                Text.assemble(
                    ("› ran ", TEAL), (f"fs blip {scope}", f"bold {TEAL}")
                )
            )
        elif kind == writes.WHY:
            self.why_for = model.key
            self.query_one(FocusView).paint()
            self.say(Text("› why it failed · esc back to the actions", style="dim"))
        elif kind == forms.SCHEDULE:
            self._open_schedule(model)
        elif kind in writes.WRITES or kind == forms.TAKEOVER:
            self._start_write(model, kind)
        elif kind == space_ui.REBIND:
            self._open_picker(model)
        elif kind == space_ui.PARAMS:
            self._change_params(model)
        elif kind == "show":
            self.say(
                Text.assemble(
                    ("› ", TEAL),
                    (show_line(model), f"bold {TEAL}"),
                    ("   prints these rows · run it in a shell", "dim"),
                )
            )
        elif kind == "back":
            self.action_back()

    # -- the writes (#146) ----------------------------------------------

    def _refused(self, model: radar.Model | str, why: str) -> None:
        """A write stopped before any plan: one `✗` line, nothing sent. The
        line goes under the item, or under the card whose key is given."""
        line = Text(f"{GLYPH_FAIL} {why}", style=KPI_BAD, no_wrap=True)
        line.overflow = "ellipsis"
        key = model if isinstance(model, str) else model.key
        self.results[key] = line
        self.query_one(FocusView).paint()
        self.say(
            Text.assemble(
                ("› ✗ refused ", STATE_STYLE[radar.FAIL]),
                (f"· {why} Nothing was sent.", "dim"),
            )
        )

    def _checked(self, name: str, key: str) -> Profile | None:
        """The profile of client `name` when a write may be planned for it,
        checked here with no read: one write at a time, a profile on this
        machine, then the gate's order, the write opt-in and the profile flag
        (`gate.check_tenant`). Else `None`, and the refusal is said under
        `key`. A read-only client and a client with no write opt-in never
        get a plan, nor a model picker."""
        if self.writing:
            self.say(Text(f"› {ONE_WRITE}", style="dim"))
            return None
        client = next((c for c in self.estate.clients if c.name == name), None)
        profile = self.profile(name)
        if client is None or profile is None:
            self._refused(key, NO_PROFILE.format(client=name))
            return None
        try:
            gate.check_tenant(profile)
        except gate.GateRefused as exc:
            self._refused(key, exc.message)
            return None
        if client.read_only:
            self._refused(key, READ_ONLY.format(client=name))
            return None
        return profile

    def _fictional_writable(self, name: str, key: str) -> bool:
        """On the fictional fleet: a read-only client is refused, as a real
        one is. Nothing is planned for any client: there is no tenant."""
        client = next((c for c in self.estate.clients if c.name == name), None)
        if client is None or client.read_only:
            self._refused(key, READ_ONLY.format(client=name))
            return False
        return True

    def _start_write(self, model: radar.Model, kind: str) -> None:
        """Check the client and the tenant here, with no read, then hand the
        write to the gate in a worker."""
        profile = self._checked(model.client, model.key)
        if profile is None:
            return
        if kind in forms.ITEM_KINDS:
            found = forms.item_write(model, kind, profile, self.form)
        else:
            found = writes.write_for(model, kind, profile)
        if found is None:
            self._refused(model, NOT_LINKED.format(client=model.client))
            return
        self._launch(model, *found)

    def _launch(
        self, model: radar.Model | str, write: gate.WriteType, target: gate.Target
    ) -> None:
        """Hand one checked write to the gate, in a worker: for an item, or
        for the card whose key is given (the access picker, #154)."""
        key = model if isinstance(model, str) else model.key
        self.writing = key
        self.results[key] = Text(f"{GLYPH_RUNNING} planning", style="dim")
        self.query_one(FocusView).paint()
        self.say(Text("› planning through the gate · nothing is sent", style="dim"))
        self.run_worker(
            partial(self._write, key, write, target),
            thread=True,
            group="radar-write",
        )

    # -- the v0.7 forms (#154) --------------------------------------------

    def _open_schedule(self, model: radar.Model) -> None:
        """The schedule form, in the place of the action list. A refused
        client gets no form, as it gets no plan. Nothing is read."""
        if self.writing:
            self.say(Text(f"› {ONE_WRITE}", style="dim"))
            return
        zone = "UTC"
        if self.fictional:
            if not self._fictional_writable(model.client, model.key):
                return
        else:
            profile = self._checked(model.client, model.key)
            if profile is None:
                return
            if writes.linked_name(profile, model.row.workspace_id) is None:
                self._refused(model, NOT_LINKED.format(client=model.client))
                return
            zone = profile.zone
        self.results.pop(model.key, None)
        rows = self.schedules.get(model.key)
        self.form = forms.form_of(model, rows, zone, self.now().date())
        self.query_one(FocusView).paint()
        self.say(Text(FORM_HINT.format(what="change schedule"), style="dim"))

    def open_access(self, card: space_ui.Card) -> None:
        """`Change access` on the workspace card: the access picker in place
        of the card's actions, under its facts. The members are one read of
        the tenant, in a worker, and only for a client that may plan a
        write: a refused client gets no picker and is not read."""
        key = card.key
        if self.fictional:
            if self.writing:
                self.say(Text(f"› {ONE_WRITE}", style="dim"))
                return
            if not self._fictional_writable(card.client, key):
                return
            profile = None
        else:
            profile = self._checked(card.client, key)
            if profile is None:
                return
        name = card.name
        if profile is not None:
            linked = writes.linked_name(profile, card.workspace_id)
            if linked is None:
                # Refused as `_open_schedule` refuses: no picker, no read.
                why = ACCESS_NOT_LINKED.format(client=card.client, workspace=name)
                self._refused(key, why)
                return
            name = linked
        self._hand(None)
        self.results.pop(key, None)
        form = forms.AccessForm(key, card.client, name, card.workspace_id)
        self.access = form
        pane = self.query_one(FocusView)
        if profile is None:
            form.members = fictional_access(card.client, card.name)
            pane.paint()
            self.say(Text(FORM_HINT.format(what="change access"), style="dim"))
            return
        pane.paint()
        self.run_worker(
            partial(self._read_access, profile, form),
            thread=True,
            group="radar-access",
            exclusive=True,
        )

    def _read_access(self, profile: Profile, form: forms.AccessForm) -> None:
        """The role assignments, fresh GETs with the budget checked before
        each page, as before a schedule read beside a check: a list of
        `access_write.MAX_PAGES` pages never runs the budget past its floor."""
        rows: tuple[access_write.Assignment, ...] | None = None
        why = ""
        where = f"{profile.name}/{form.workspace}"
        try:
            with estate_port.open_client(profile, fresh=True) as client:
                client.hold_first = True

                def page(path: str) -> Any:
                    spent = _budget_break(client)
                    if spent.any:
                        raise _BudgetHeld(pause_word(spent))
                    return client.read_path(path)

                rows = access_write.read_assignments(form.workspace_id, page, where)
        except _BudgetHeld as exc:
            why = str(exc)
        except RateBudgetExceededError:
            # The budget ran out mid-read, after the check passed: a budget
            # stop, never a plain failure (`RestError` is its base).
            why = pause_word(PollBreak(budget_until=self.now()))
        except (AuthRequiredError, ThrottledError) as exc:
            why = pause_word(_pause_for(exc))
        except RestError as exc:
            why = call_of(str(exc)) or type(exc).__name__
        except gate.GateRefused as exc:
            why = exc.message
        self._from_thread(self._access_read, form, rows, why)

    def _access_read(
        self,
        form: forms.AccessForm,
        rows: tuple[access_write.Assignment, ...] | None,
        why: str,
    ) -> None:
        if self.access is not form:
            return  # the picker closed while it was read
        if rows is None:
            form.closed = True
            line = MEMBERS_NOT_READ.format(glyph=GLYPH_FAIL, why=why)
            self.results[form.key_of] = Text(line, style=KPI_BAD)
            self.say(Text(f"› {line}", style=KPI_BAD))
        else:
            form.members = rows
            self.say(Text(FORM_HINT.format(what="change access"), style="dim"))
        self.query_one(FocusView).paint()

    def form_key(self, key: str, character: str | None) -> None:
        """One key into the open schedule form or access picker."""
        if self.access is not None:
            self._access_key(key, character)
            return
        form = self.form
        if form is None:
            return
        said = form.key(key, character)
        if said == writes.LEFT:
            self.form = None
            self.say(Text(FORM_LEFT, style="dim"))
        elif said == forms.PLAN and self.fictional:
            self.say(Text(FORM_FICTIONAL, style="dim"))
        elif said == forms.PLAN:
            # `⏎` swaps the form for the plan: the gate reads the schedule as
            # it is now, and the confirm takes the block.
            self._start_write(form.model, forms.SCHEDULE)
            if self.writing == form.model.key:
                self._reread = form.model
            self.form = None
        self.query_one(FocusView).paint()

    def _access_key(self, key: str, character: str | None) -> None:
        form = self.access
        assert form is not None
        said = form.key(key, character)
        if said == writes.LEFT:
            # Back to the card's actions; the card stays.
            self.access = None
            self.query_one(FocusView).paint()
            self.say(Text(FORM_LEFT, style="dim"))
            return
        if said == forms.PLAN and self.fictional:
            self.say(Text(FORM_FICTIONAL, style="dim"))
        elif said == forms.PLAN:
            self._start_access(form)
        self.query_one(FocusView).paint()

    def _start_access(self, form: forms.AccessForm) -> None:
        """The one change of the picker, through the gate. The picker takes
        no key after it: the next change reads the list again."""
        profile = self._checked(form.client, form.key_of)
        if profile is None and self.writing:
            return  # one write at a time: the picker stays as it is
        form.closed = True
        if profile is None:
            return
        self._launch(form.key_of, form.change(), gate.Target(profile, form.workspace))

    def _from_thread(self, callback: Callable[..., Any], *args: Any) -> None:
        """Run on the screen from a worker; a screen that closed hears nothing."""
        try:
            self.app.call_from_thread(callback, *args)
        except RuntimeError:
            pass

    def _write(self, key: str, write: gate.WriteType, target: gate.Target) -> None:
        """The whole gate, in a worker: `cli/gate.run_write`, with the confirm
        in the pane and every line it says kept for the pane of `key` (an
        item, or a workspace's access picker). Whatever ends the run, an
        exception too, the slot of the one write is freed."""
        said: list[str] = []
        code = EXIT_ERROR
        try:
            code = cli_gate.run_write(
                write,
                target,
                json_mode=False,
                screen=writes.PaneConfirm(
                    show=lambda plan, answer: self._from_thread(
                        self._open_confirm, key, plan, answer
                    ),
                    forget=lambda answer: self._from_thread(self._forget, answer),
                    wait=CONFIRM_WAIT,
                ),
                say=said.append,
            )
        except Exception as exc:  # noqa: BLE001 - any end frees the slot
            said.append(STOPPED.format(glyph=GLYPH_FAIL, kind=type(exc).__name__))
        finally:
            self._from_thread(self._write_done, key, said, code)

    def _forget(self, answer: writes.Answer) -> None:
        """A confirm that timed out: closed, so later keys type nowhere."""
        if self._answer is answer:
            self._answer, self.confirm, self.box = None, None, None
            self.query_one(FocusView).paint()

    def _open_confirm(
        self,
        key: str,
        plan: gate.Plan,
        answer: writes.Answer,
    ) -> None:
        pane = self.query_one(FocusView)
        if pane.model is not None:
            shown: str | None = pane.model.key
        else:
            # The access picker of the open card (#154).
            shown = pane.card.key if pane.card is not None else None
        if shown != key:
            answer.put_nowait(None)  # the person moved on: the plan is for no one
            return
        self.confirm = writes.Confirm(key, plan)
        self._answer = answer
        self.results.pop(key, None)
        pane.paint()
        self.say(
            Text(
                "› type to confirm · ⏎ when it matches · esc leaves · "
                "nothing is sent before every field matches",
                style="dim",
            )
        )

    def _hand(self, words: list[str] | None) -> None:
        """Close the confirm or the workspace plan, and give its worker the
        typed words, or `None`."""
        answer, self._answer = self._answer, None
        self.confirm, self.box = None, None
        if answer is not None:
            answer.put_nowait(words)

    def confirm_key(self, key: str, character: str | None) -> None:
        """One key of the open confirm, or of the open workspace plan."""
        confirm: writes.Confirm | space_ui.Box | None = self.confirm or self.box
        if confirm is None:
            return
        said = confirm.key(key, character)
        if said == writes.DONE and self.box is not None and self._answer is None:
            # The fictional fleet: the words match, and there is no tenant.
            key_of = self.box.key_of
            self.box = None
            self.results[key_of] = Text(FICTIONAL_SENT, style="dim")
            self.say(Text(f"› {FICTIONAL_SENT}", style="dim"))
        elif said == writes.DONE:
            self._hand(list(confirm.typed))
            self.results[confirm.key_of] = Text(
                f"{GLYPH_RUNNING} sending through the gate", style="dim"
            )
            self.say(Text("› sending through the gate …", style="dim"))
        elif said == writes.LEFT:
            self._hand(None)
        self.query_one(FocusView).paint()

    def close_why(self) -> None:
        self.why_for = None
        self.query_one(FocusView).paint()

    def _write_done(self, key: str, said: list[str], code: int) -> None:
        self.writing = ""
        line = writes.result_line(said, code)
        self.results[key] = line
        self.query_one(FocusView).paint()
        self.say(Text.assemble(("› ", TEAL), line.copy()))
        model, self._reread = self._reread, None
        if model is not None and model.key == key and code == EXIT_CLEAN:
            self._read_back_schedule(model)

    def _read_back_schedule(self, model: radar.Model) -> None:
        """After a schedule change ended done (#154): the item's schedule
        once more, one fresh GET, so the pane shows the tenant now."""
        profile = self.profile(model.client)
        if profile is None:
            return
        self.run_worker(
            partial(self._schedule_again, profile, model),
            thread=True,
            group="radar-schedule",
        )

    def _schedule_again(self, profile: Profile, model: radar.Model) -> None:
        """One fresh read of one schedule, with the budget checked first. A
        spent budget, a sign-in or a throttle is a pause: the pane keeps the
        schedule it had and says why. A read that fails leaves it unknown."""
        rows: Sequence[Any] | None = None
        pause = PollBreak()
        row = model.row
        try:
            with estate_port.open_client(profile, fresh=True) as client:
                pause = _budget_break(client)
                if not pause.any:
                    client.hold_first = True
                    job = job_type(row.type)
                    if job is None:
                        read = client.refresh_schedule(row.workspace_id, row.item_id)
                    else:
                        read = client.job_schedules(row.workspace_id, row.item_id, job)
                    rows = tuple(read.rows)
        except (AuthRequiredError, ThrottledError) as exc:
            pause = _pause_for(exc)
        except RateBudgetExceededError:
            # Out of budget mid-read: a pause, so the shown schedule stays.
            pause = PollBreak(budget_until=self.now())
        except RestError:
            rows = None
        self._from_thread(self._read_back_done, model, rows, pause)

    def _read_back_done(
        self, model: radar.Model, rows: Sequence[Any] | None, pause: PollBreak
    ) -> None:
        """A paused read-back keeps the schedule the pane holds: never blank."""
        if pause.any:
            rows = self.schedules.get(model.key)
        self._schedule_done(model, rows, pause)

    # -- the v0.6 item rows (#149) ----------------------------------------

    def _open_picker(self, model: radar.Model) -> None:
        """`Rebind a report`: the model picker in place of the actions. The
        checks run first, so a refused client never gets a list. No model is
        picked until `⏎`: there is never a default."""
        report = space_ui.first_report(model)
        if report is None:
            return
        if self.fictional:
            if not self._fictional_writable(model.client, model.key):
                return
        elif self._checked(model.client, model.key) is None:
            return
        choices = space_ui.choices_for(self.estate, model)
        self.picker = space_ui.Picker(model.key, model.client, report, choices)
        self.query_one(FocusView).paint()
        self.say(Text(f"› {space_ui.PICK_KEYS}", style="dim"))

    def picker_key(self, key: str) -> None:
        picker = self.picker
        if picker is None:
            return
        said = picker.key(key)
        pane = self.query_one(FocusView)
        if said == space_ui.LEFT:
            self.picker = None
            self.say(Text(PICKER_LEFT, style="dim"))
        elif said == space_ui.PICKED and picker.chosen is not None:
            self.picker = None
            model = pane.model
            if model is not None and model.key == picker.key_of:
                self._start_rebind(model, picker.report, picker.chosen)
        pane.paint()

    def _start_rebind(
        self, model: radar.Model, report: board.ItemRow, chosen: radar.Model
    ) -> None:
        """The rebind of `report` to the model the person picked, through the
        gate and the pane confirm (#151's write type)."""
        if self.fictional:
            self.say(
                Text(
                    "› "
                    + FICTIONAL_REBIND.format(
                        client=model.client,
                        report=report.name,
                        workspace=chosen.row.workspace,
                        model=chosen.row.name,
                    ),
                    style="dim",
                )
            )
            return
        profile = self._checked(model.client, model.key)
        if profile is None:
            return
        report_space = writes.linked_name(profile, report.workspace_id)
        model_space = writes.linked_name(profile, chosen.row.workspace_id)
        if report_space is None or model_space is None:
            self._refused(model, NOT_LINKED.format(client=model.client))
            return
        write = rebind_write.Rebind(
            report_id=report.item_id,
            report=report.name,
            model_id=chosen.row.item_id,
            model=chosen.row.name,
            model_workspace=model_space,
            reads_in=rebind_write.default_reads_in(profile, report_space),
            report_type=report.type or rebind_write.REPORT_TYPE,
        )
        self._launch(model, write, gate.Target(profile, report_space))

    def _change_params(self, model: radar.Model) -> None:
        """`Change parameters`: the pane takes no value, so the shell does.
        `fs params` prints the parameters, the person types `name=value`
        lines, and `fs params --set` runs them through the gate with its own
        typed confirm. The screen sends nothing itself.

        It runs this very install (`own_fs`), never an `fs` found on `PATH`:
        a write is never handed to a program the screen did not come from.
        The workspace is the linked name the gate checks."""
        profile = self._checked(model.client, model.key)
        if profile is None:
            return
        linked = writes.linked_name(profile, model.row.workspace_id)
        if linked is None:
            self._refused(model, NOT_LINKED.format(client=model.client))
            return
        scope = f"{model.client}/{model.row.name}"
        where = ["--workspace", linked]
        settings: list[str] = []
        try:
            with self.app.suspend():
                subprocess.run([*own_fs(), "params", scope, *where], check=False)
                while line := input(ASK_SET).strip():
                    settings += ["--set", line]
                if settings:
                    subprocess.run(
                        [*own_fs(), "params", scope, *where, *settings],
                        check=False,
                    )
                input("\n  ⏎ back to Radar ")
        except (OSError, EOFError, SuspendNotSupported) as exc:
            self.say(Text(f"› ⚠ could not run fs params: {exc}", style=WARN_AMBER))
            return
        word = f"fs params {scope} --set" if settings else f"fs params {scope}"
        self.say(Text.assemble(("› ran ", TEAL), (word, f"bold {TEAL}")))

    # -- the workspace card (#149) ----------------------------------------

    def card_for(self, scope: radar.Scope) -> space_ui.Card | None:
        """The card of the workspace in `scope`, or `None` for a client or
        every client. Local config, the repo and the journal: no tenant."""
        ci, wi = scope
        if ci is None or wi is None:
            return None
        client = self.estate.clients[ci]
        space = client.spaces[wi]
        if self.fictional:
            return space_ui.fictional_card(client, space)
        return space_ui.real_card(client, space, self.profile(client.name), self.repos)

    def action_scope_enter(self) -> None:
        """`⏎` on the scope list: a workspace opens its card in the pane;
        a client, or every client, goes to the table."""
        card = self.card_for(self.scope)
        if card is None:
            self.action_to_table()
            return
        pane = self.query_one(FocusView)
        pane.show_card(card)
        pane.focus()
        self.say(Text(CARD_KEYS, style="dim"))

    def act_card(self, card: space_ui.Card, kind: str) -> None:
        """One action of the card. Only a row the card offers runs."""
        offered_here = {k for _, _, k in card_actions(card) if writes.pickable(k)}
        if kind not in offered_here:
            return
        if kind == "back":
            self.action_to_scope()
        elif kind == "copy":
            if self.fictional:
                self.say(Text(f"› {FICTIONAL_NO_LINK}", style="dim"))
                return
            outcome = clipboard.copy(self.app, card.url)
            self.say(clipboard.line(outcome, "the link of the workspace"))
        elif kind in space_ui.SPACE_WRITES:
            self._start_card_write(card, kind)
        elif kind == forms.ACCESS:
            self.open_access(card)

    def _start_card_write(self, card: space_ui.Card, kind: str) -> None:
        """The checks of `_checked`, then the write in a worker. On the
        fictional fleet the plan comes from `core/demo.py`, and nothing is
        sent."""
        if self.fictional:
            if self.writing:
                self.say(Text(f"› {ONE_WRITE}", style="dim"))
            elif self._fictional_writable(card.client, card.key):
                self._show_box(card, space_ui.fictional_plan(kind, card))
            return
        profile = self._checked(card.client, card.key)
        if profile is None:
            return
        name = writes.linked_name(profile, card.workspace_id)
        if name is None:
            self._refused(card.key, NOT_LINKED.format(client=card.client))
            return
        self.writing = card.key
        self.results[card.key] = Text(f"{GLYPH_RUNNING} planning", style="dim")
        self.query_one(FocusView).paint()
        self.say(Text("› planning through the gate · nothing is sent", style="dim"))
        self.run_worker(
            partial(self._card_write, card, kind, gate.Target(profile, name)),
            thread=True,
            group="radar-write",
        )

    def _card_write(
        self, card: space_ui.Card, kind: str, target: gate.Target
    ) -> None:
        """One workspace write, in a worker, through the path of its command:
        `fs deploy --confirm` (`cli/deploy.confirm_deploy`), `fs git commit`
        and `fs git update`, `fs pipeline --to`; each one `cli/gate.run_write`
        with the pane confirm. Whatever ends it, the slot is freed."""
        said: list[str] = []
        code = EXIT_ERROR
        made: list[gate.WriteType] = []
        confirm = writes.PaneConfirm(
            show=lambda plan, answer: self._from_thread(
                self._open_box, card, kind, made, plan, answer
            ),
            forget=lambda answer: self._from_thread(self._forget, answer),
            wait=CONFIRM_WAIT,
        )
        try:
            if kind == space_ui.DEPLOY and card.repo is not None:
                with stage_seam.stage(
                    card.repo, target.stage, tmp=None, profile=target.profile
                ) as staged:
                    # The scope of `fs deploy`: the profile and the linked
                    # name the gate checks.
                    scope = f"{target.profile.name}/{target.workspace}"
                    deploy = deploy_write.Deploy(
                        root=card.repo, scope=scope, staged=staged
                    )
                    made.append(deploy)
                    code = cli_deploy.confirm_deploy(
                        deploy,
                        target,
                        json_mode=False,
                        plan_hash=None,
                        screen=confirm,
                        say=said.append,
                    )
            else:
                write: gate.WriteType
                if kind == space_ui.COMMIT:
                    write = git_write.GitCommit()
                elif kind == space_ui.UPDATE:
                    write = git_write.GitUpdate()
                elif kind == space_ui.PIPELINE:
                    pipelines = cli_pipeline.read_pipelines(target.profile, None)
                    write = space_ui.stage_deploy_for(
                        pipelines, card.client, target.workspace
                    )
                else:
                    raise ValueError(f"no workspace write {kind!r}")
                made.append(write)
                code = cli_gate.run_write(
                    write, target, json_mode=False, screen=confirm, say=said.append
                )
        except (params_core.ParamsError, space_ui.NoStage) as exc:
            said.append(f"{GLYPH_FAIL} {exc}")
        except cli_pipeline.Stop as exc:
            said.append(f"{GLYPH_FAIL} {exc.message}")
        except Exception as exc:  # noqa: BLE001 - any end frees the slot
            said.append(STOPPED.format(glyph=GLYPH_FAIL, kind=type(exc).__name__))
        finally:
            self._from_thread(self._card_done, card, kind, made, said, code)

    def _show_box(self, card: space_ui.Card, plan: space_ui.SpacePlan) -> None:
        """The plan in place of the card's actions, under its facts."""
        pane = self.query_one(FocusView)
        self.box = space_ui.Box(card.key, plan)
        self.results.pop(card.key, None)
        pane.paint()
        if plan.refused:
            said = plan.said or f"{GLYPH_FAIL} refused · {plan.refused}"
            self.say(Text(REFUSED_KEYS.format(said=said), style="dim"))
        else:
            does = f"{plan.does} · " if plan.does else ""
            self.say(Text(f"› {does}{PLAN_KEYS}", style="dim"))

    def _open_box(
        self,
        card: space_ui.Card,
        kind: str,
        made: Sequence[gate.WriteType],
        plan: gate.Plan,
        answer: writes.Answer,
    ) -> None:
        """The gate made the plan: show it, with the fields, for the words."""
        pane = self.query_one(FocusView)
        if pane.card is None or pane.card.key != card.key:
            answer.put_nowait(None)  # the person moved on: the plan is for no one
            return
        write = made[0] if made else None
        if isinstance(write, deploy_write.Deploy):
            shown = space_ui.deploy_plan(plan, write.result)
        else:
            shown = space_ui.change_plan(kind, plan)
        self._answer = answer
        self._show_box(card, shown)

    def _card_done(
        self,
        card: space_ui.Card,
        kind: str,
        made: Sequence[gate.WriteType],
        said: list[str],
        code: int,
    ) -> None:
        """The end of a workspace write. A plan the preflight or a Git
        conflict refused shows in the pane with no field; any other end is
        the result line under the actions."""
        self.writing = ""
        write = made[0] if made else None
        last = said[-1] if said else ""
        refused: space_ui.SpacePlan | None = None
        if (
            code != 0
            and isinstance(write, deploy_write.Deploy)
            and write.result is not None
            and write.result.failures
        ):
            refused = space_ui.refused_deploy(write.result, card.name, card.stage, last)
        elif (
            code != 0
            and kind in (space_ui.COMMIT, space_ui.UPDATE)
            and space_ui.CONFLICT_WORDS in last
        ):
            refused = space_ui.refused_plan(kind, card.name, card.stage, last)
        pane = self.query_one(FocusView)
        if refused is not None and pane.card is not None and pane.card.key == card.key:
            self._show_box(card, refused)
            return
        line = writes.result_line(said, code)
        self.results[card.key] = line
        pane.paint()
        self.say(Text.assemble(("› ", TEAL), line.copy()))

    def on_unmount(self) -> None:
        self._hand(None)  # a worker that waits on a confirm ends: nothing sent

    def _sort(self, col: int) -> None:
        table = self.query_one(ModelTable)
        keep = table.current_key()
        if col == table.sort_col:
            table.reverse = not table.reverse
        else:
            table.sort_col, table.reverse = col, False
        table.fill(self.estate, self.scope, keep)
        label = COLUMNS[KINDS[col]][0] or "status"
        self.say(
            Text.assemble(
                ("› sorted by ", TEAL),
                (label, f"bold {TEAL}"),
                (" ▼ descending" if table.reverse else " ▲ ascending", "dim"),
            )
        )

    def action_next_sort(self) -> None:
        self._sort((self.query_one(ModelTable).sort_col + 1) % len(KINDS))

    def action_reverse(self) -> None:
        self._sort(self.query_one(ModelTable).sort_col)

    def action_check(self) -> None:
        if self.fictional:
            self.say(Text("› fictional fleet · nothing to check", style="dim"))
            return
        ci, wi = self.scope
        which = [
            (c, w)
            for c, client in enumerate(self.estate.clients)
            if ci is None or c == ci
            for w in range(len(client.spaces))
            if wi is None or w == wi
        ]
        if not which:
            return
        full = [] if wi is not None else [
            client.name
            for c, client in enumerate(self.estate.clients)
            if ci is None or c == ci
        ]
        if not self.busy:
            now = self.now()
            for name in full:
                self.due[name] = checks.next_slot(name, self.due, now, self.every)
        self._check(which, fresh=True, full=full, again=True)

    def _close_card(self) -> None:
        """Leave the workspace card: its plan closes, nothing is sent."""
        pane = self.query_one(FocusView)
        if pane.card is None:
            return
        if self.box is not None:
            self._hand(None)
        pane.show(None)

    def action_to_table(self) -> None:
        self._close_card()
        self.query_one(ModelTable).focus()
        self._show_current()

    def action_to_scope(self) -> None:
        self._close_card()
        self.query_one(ScopeList).focus()
        self.say(self._empty_hint())

    def action_to_pane(self) -> None:
        model = self.query_one(FocusView).model
        if model:
            if not self._asked:
                # Opening the pane asks for the item: its schedule is read, as
                # a move of the cursor would read it (#184).
                self._asked = True
                if model.key not in self.schedules:
                    self._want_schedule(model)
            self.query_one(FocusView).focus()
            self.say(
                Text(
                    "› ↑↓ pick an action · ⏎ run · o portal · c copy link · "
                    "esc back to the table",
                    style="dim",
                )
            )
        elif self.query_one(ModelTable).has_focus:
            # An empty scope: say so, so `→` is never a key that does nothing.
            self.say(Text("› nothing to open in this scope · ← back", style="dim"))

    def action_leave_pane(self) -> None:
        """`←` or `esc` in the pane: back where the keys came from. A
        workspace card was opened from the list, an item from the table."""
        pane = self.query_one(FocusView)
        if pane.card is not None and pane.model is None:
            self.action_to_scope()
        else:
            self.action_to_table()

    def action_back(self) -> None:
        pane = self.query_one(FocusView)
        if pane.has_focus:
            self.action_leave_pane()
        elif self.query_one(ModelTable).has_focus:
            self.action_to_scope()
        elif len(self.app.screen_stack) > 2:
            self.app.pop_screen()
        else:
            self.app.exit()


class RadarApp(NativeApp):
    """`fs radar` on its own: Radar, and `q` or `esc` back to the shell."""

    def __init__(
        self,
        profiles: Sequence[Profile],
        target: WatchScope | None = None,
        *,
        fresh: bool = False,
        interval: int | None = None,
        fictional: bool = False,
        repos: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        self._screen = RadarScreen(
            profiles,
            target,
            fresh=fresh,
            interval=interval,
            fictional=fictional,
            repos=repos,
        )

    def on_mount(self) -> None:
        self.push_screen(self._screen)
