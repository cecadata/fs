"""`fs schedule` (#78): read or change the schedule of a model or a run item.
No screen.

- `fs schedule <client>/<item>` (also `fs schedule show`) is a read: the
  schedule of a model (its refresh schedule), or each schedule of a run
  item, with the clock times in the profile's time zone (`Profile.zone`).
- `fs schedule set <client>/<item> [--on|--off] [--days ...] [--times ...]
  [--tz ...]` is a write: one call of `cli/gate.run_write` with the write
  type of `core/writes/schedule.py`. The plan print ends with the 24-hour
  slot strip of the days the schedule runs (the lock of #154: the strip is
  the CLI's only); `--json` gives the slot list in `slots`.
- The item is found as `fs cancel` finds one: by name, in every linked
  workspace, `--workspace` and `--type` to narrow. The tenant and the
  `read_only` flag are checked before the item lists are read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

import typer
from rich.cells import cell_len

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import lookup
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_FINDINGS, app_context
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.cli.tokens import (
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_WARN,
    SLOT_CLASH,
    SLOT_FREE,
    SLOT_OTHER,
    SLOT_THIS,
)
from fabricsensei.core import board, gate, runs
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes import schedule as schedule_write
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: What `unanswered` names when the schedule could not be read, or a flag
#: is wrong before the gate.
UNANSWERED_SCHEDULE = schedule_write.REFUSED_SCHEDULE

#: Every line a person sees from these commands, besides the gate's and the
#: write type's.
SHOW_HEAD = "schedule · {client}/{workspace}/{item} · {word} · times in {zone}"
SHOW_NONE = GLYPH_OFF + " no schedule"
SHOW_ROW = "{glyph} {state} · {when}"
SHOW_SET = "  set in {zone}: {when}{more}"
SHOW_MAIL = " · failure mail {state}"
SHOW_ID = " · id {id}"
SHOW_ENDS = " · ends {end}"
NOT_READ = "{where}: the schedule could not be read ({call})."
STRIP_HEAD = "  slots · {zone} · {days}"
STRIP_KEY = (
    f"    {SLOT_THIS} this item · {SLOT_OTHER} another item · "
    f"{SLOT_CLASH} collision · {SLOT_FREE} free"
)
LIST_HEAD = "schedules · {client} · times in {zone} · any day"
LIST_WORKSPACE = "{workspace}"
LIST_RULER = "  {pad}{ruler}"
LIST_ROW = "  {name} {cells}"
LIST_ALL = "all"
LIST_NOT_READ = GLYPH_WARN + " {count} items not read"
LIST_WS_NOT_READ = GLYPH_WARN + " {workspace}: the item list could not be read ({call})"
NO_CLIENT = "no client — name one: `fs schedule list <client>`."

#: One cell of the slot strip per state (`cli/tokens.py`).
SLOT_GLYPHS = {
    schedule_write.SLOT_FREE: SLOT_FREE,
    schedule_write.SLOT_THIS: SLOT_THIS,
    schedule_write.SLOT_OTHER: SLOT_OTHER,
    schedule_write.SLOT_COLLISION: SLOT_CLASH,
}

schedule_app = typer.Typer(
    name="schedule",
    help="Read or change the schedule of a model or a run item. "
    "`fs schedule <client>/<item>` is `fs schedule show`.",
    no_args_is_help=False,
)

ScopeArgument = Annotated[
    str,
    typer.Argument(
        help="client/name — e.g. acme/Sales. The name is matched in every "
        "linked workspace.",
        show_default=False,
    ),
]
OnOption = Annotated[
    bool | None,
    typer.Option(
        "--on/--off",
        help="Switch the schedule on or off. --off changes nothing else.",
        show_default=False,
    ),
]
DaysOption = Annotated[
    str | None,
    typer.Option("--days", help="The days it runs: mon,tue,wed,thu,fri,sat,sun."),
]
TimesOption = Annotated[
    str | None,
    typer.Option("--times", help="The times it starts, on :00 or :30: 06:00,18:30."),
]
ZoneOption = Annotated[
    str | None,
    typer.Option(
        "--tz",
        help="The time zone of --times, an IANA name. Without it the client's "
        "time zone (`fs clients edit --time-zone`), else UTC.",
    ),
]
ScheduleOption = Annotated[
    str | None,
    typer.Option(
        "--schedule",
        help="The id of the schedule to change, when a run item has more than one.",
    ),
]


def routed(args: Sequence[str], commands: Mapping[str, Any]) -> list[str]:
    """`fs schedule <client>/<item>` is `fs schedule show <client>/<item>`."""
    words = list(args)
    if words and words[0] not in commands and not words[0].startswith("-"):
        return ["show", *words]
    return words


def _is_schedulable(item_type: Any) -> bool:
    return lookup.is_model(item_type) or runs.is_run_item(item_type)


def _today() -> Any:
    return datetime.now(UTC).date()


# -- the read -----------------------------------------------------------------


def _rows(found: lookup.Found) -> list[Mapping[str, Any]]:
    """The schedule rows of one item: the refresh schedule of a model (none
    on a `404` or a `403`), or the schedules of a run item."""
    where = f"{found.profile.name}/{found.workspace}/{found.name}"
    try:
        with estate.open_client(found.profile, fresh=True) as client:
            if lookup.is_model(found.item_type):
                return list(
                    client.refresh_schedule(found.workspace_id, found.item_id).rows
                )
            job = runs.job_type(found.item_type) or ""
            return list(
                client.job_schedules(found.workspace_id, found.item_id, job).rows
            )
    except RestError as exc:
        if lookup.is_model(found.item_type) and exc.status_code in (403, 404):
            return []
        call = call_of(str(exc)) or type(exc).__name__
        raise lookup.NotFound(
            UNANSWERED_SCHEDULE, NOT_READ.format(where=where, call=call)
        ) from None


def _row_of(
    found: lookup.Found, row: Mapping[str, Any], zone: str
) -> dict[str, Any]:
    """One schedule as `--json` gives it."""
    model = lookup.is_model(found.item_type)
    slots = schedule_write.model_slots(row) if model else schedule_write.item_slots(row)
    if slots is None:  # pragma: no cover - a row is a mapping
        slots = schedule_write.Slots(False)
    config = row.get("configuration") if not model else row
    config = config if isinstance(config, Mapping) else {}
    owned = isinstance(row.get("owner"), Mapping)
    end = schedule_write.schedule_moment(config.get("endDateTime"))
    return {
        "id": None if model else str(row.get("id") or ""),
        "enabled": slots.enabled,
        "kind": slots.kind,
        "days": [schedule_write.DAY_NAMES[day] for day in slots.days],
        "times": list(slots.times),
        "interval": slots.interval,
        "tenant_zone": redact_text(str(config.get("localTimeZoneId") or "")),
        "local": schedule_write.local_groups(slots, zone, _today()),
        "notify": (str(row.get("notifyOption") or "") or None) if model else None,
        "owner": schedule_write.schedule_owner(row) if owned else None,
        "ends": end.strftime("%Y-%m-%dT%H:%M:%SZ") if end is not None else None,
    }


def _day_words(names: Sequence[str]) -> str:
    return schedule_write.days_words(
        [schedule_write.DAY_NAMES.index(name) for name in names]
    )


def _when(row: Mapping[str, Any]) -> str:
    """The schedule in the profile's zone, as a person reads it."""
    if row["kind"] == "cron":
        return schedule_write.EVERY.format(minutes=row["interval"])
    if row["kind"] == "monthly":
        return schedule_write.MONTHLY
    groups = [
        f"{_day_words(group['days'])} {schedule_write.times_words(group['times'])}"
        for group in row["local"]
    ]
    return "; ".join(groups) or schedule_write.NO_TIMES


@schedule_app.command("show")
def show(
    ctx: typer.Context,
    scope: ScopeArgument,
    workspace: lookup.WorkspaceOption = None,
    kind: lookup.TypeOption = None,
) -> None:
    """The schedule of a model or a run item, in the client's time zone. A
    read: no write."""
    context = app_context(ctx)
    try:
        profile, name = lookup.parse(
            context, scope, noun="model or run item", command="fs schedule"
        )
        found = lookup.find(
            profile, name, workspace=workspace, wanted=_is_schedulable,
            noun="model or run item", kind=kind,
        )  # fmt: skip
        rows = [_row_of(found, row, profile.zone) for row in _rows(found)]
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    word = runs.type_word(found.item_type)
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": found.workspace,
                "workspace_id": found.workspace_id,
                "item": found.name,
                "item_id": found.item_id,
                "type": word,
                "zone": profile.zone,
                "count": len(rows),
                "schedules": rows,
            }
        )
        raise typer.Exit(EXIT_CLEAN)
    out = console()
    lines = [
        SHOW_HEAD.format(
            client=profile.name, workspace=found.workspace, item=found.name,
            word=word, zone=profile.zone,
        )
    ]  # fmt: skip
    if not rows:
        lines.append(SHOW_NONE)
    for row in rows:
        on = row["enabled"]
        lines.append(
            SHOW_ROW.format(
                glyph=GLYPH_PASS if on else GLYPH_OFF,
                state=schedule_write.STATE_ON if on else schedule_write.STATE_OFF,
                when=_when(row),
            )
        )
        more = SHOW_ID.format(id=row["id"]) if row["id"] else ""
        if row["ends"]:
            more += SHOW_ENDS.format(end=row["ends"][:10])
        if row["notify"]:
            mail = "on" if row["notify"] == "MailOnFailure" else "off"
            more += SHOW_MAIL.format(state=mail)
        when = (
            f"{_day_words(row['days'])} · {schedule_write.times_words(row['times'])}"
            if row["kind"] == "weekly"
            else _when(row)
        )
        lines.append(
            SHOW_SET.format(zone=row["tenant_zone"] or "UTC", when=when, more=more)
        )
    for line in lines:
        out.print(safe_text(line))
    raise typer.Exit(EXIT_CLEAN)


# -- the slot grid of a client ------------------------------------------------


def _slots_of(client: Any, workspace_id: str, row: Mapping[str, Any]) -> Any:
    """The schedules of one item as `Slots`, or `None` when they could not
    be read. A model that answers `404` has none."""
    item_id = str(row.get("id") or "")
    try:
        if lookup.is_model(row.get("type")):
            body = client.refresh_schedule(workspace_id, item_id).rows
            found = [schedule_write.model_slots(one) for one in body]
            return [one for one in found if one is not None]
        job = runs.job_type(row.get("type")) or ""
        rows = client.job_schedules(workspace_id, item_id, job).rows
        return [schedule_write.item_slots(one) for one in rows]
    except RestError as exc:
        if lookup.is_model(row.get("type")) and exc.status_code == 404:
            return []
        return None


def _workspace_grid(
    client: Any, profile: Profile, workspace: str, workspace_id: str
) -> dict[str, Any]:
    """One watched workspace: one item list read, then one schedule read for
    each model and run item, stopped at the reserve of the budget."""
    entry: dict[str, Any] = {
        "workspace": workspace, "workspace_id": workspace_id, "items": [],
        "slots": [], "unread": 0, "read_error": None,
    }  # fmt: skip
    try:
        rows = client.items(workspace_id).rows
    except RestError as exc:
        entry["read_error"] = call_of(str(exc)) or type(exc).__name__
        return entry
    today = _today()
    found: list[schedule_write.Neighbour] = []
    ids: list[str] = []
    for row in rows:
        if not _is_schedulable(row.get("type")):
            continue
        if client.budget.remaining() <= budget_ledger.RESERVE:
            entry["unread"] += 1
            continue
        slots = _slots_of(client, workspace_id, row)
        if slots is None:
            entry["unread"] += 1
            continue
        hours: set[tuple[int, int]] = set()
        for one in slots:
            hours |= schedule_write.hours_in(one, profile.zone, today)
        if not hours:
            continue
        found.append(
            schedule_write.Neighbour(
                redact_text(str(row.get("displayName") or "")),
                runs.type_word(row.get("type")),
                frozenset(hours),
            )
        )
        ids.append(str(row.get("id") or ""))
    per_item, total = schedule_write.fleet_slots(found)
    entry["items"] = [
        {"item": item.name, "item_id": item_id, "type": item.word, "slots": states}
        for item, item_id, states in zip(found, ids, per_item, strict=True)
    ]
    entry["slots"] = total
    return entry


def _cells(states: Sequence[str]) -> str:
    return " ".join(SLOT_GLYPHS[state] for state in states)


@schedule_app.command("list")
def list_schedules(
    ctx: typer.Context,
    client: Annotated[
        str | None,
        typer.Argument(
            help="The client. Without it the active client.", show_default=False
        ),
    ] = None,
) -> None:
    """The slot grid of a client: for each watched workspace, each scheduled
    item and the 24 hours it starts in, in the client's time zone. A read:
    exit 1 when two items of a workspace start in the same hour."""
    context = app_context(ctx)
    try:
        profile = context.store.get(client) if client else context.profile
    except ProfileError as exc:
        raise lookup._stop(
            lookup.NotFound(lookup.UNANSWERED_PROFILE, str(exc))
        ) from None
    if profile is None:
        raise lookup._stop(
            lookup.NotFound(lookup.UNANSWERED_SCOPE, NO_CLIENT)
        )
    watched = board.watch_map(profile.watch, profile.workspace_map)
    with estate.open_client(profile, fresh=context.fresh) as reader:
        grid = [
            _workspace_grid(reader, profile, name, workspace_id)
            for name, workspace_id in sorted(watched.items())
        ]
    clash = any(
        schedule_write.SLOT_COLLISION in entry["slots"] for entry in grid
    )
    code = EXIT_FINDINGS if clash else EXIT_CLEAN
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "zone": profile.zone,
                "count": len(grid),
                "workspaces": grid,
            }
        )
        raise typer.Exit(code)
    out = console()
    out.print(safe_text(LIST_HEAD.format(client=profile.name, zone=profile.zone)))
    for entry in grid:
        out.print(safe_text(LIST_WORKSPACE.format(workspace=entry["workspace"])))
        if entry["read_error"]:
            out.print(
                safe_text(
                    LIST_WS_NOT_READ.format(
                        workspace=entry["workspace"], call=entry["read_error"]
                    )
                )
            )
            continue
        names = [row["item"] for row in entry["items"]] + [LIST_ALL]
        width = max(cell_len(name) for name in names)
        ruler = "".join(f"{hour:02d}    " for hour in range(0, 24, 3)).rstrip()
        out.print(LIST_RULER.format(pad=" " * (width + 1), ruler=ruler))
        for row in entry["items"]:
            pad = " " * (width - cell_len(row["item"]))
            line = LIST_ROW.format(name=row["item"] + pad, cells=_cells(row["slots"]))
            out.print(safe_text(line))
        pad = " " * (width - cell_len(LIST_ALL))
        out.print(LIST_ROW.format(name=LIST_ALL + pad, cells=_cells(entry["slots"])))
        if entry["unread"]:
            out.print(LIST_NOT_READ.format(count=entry["unread"]))
    out.print(STRIP_KEY)
    raise typer.Exit(code)


# -- the write ----------------------------------------------------------------


def strip_lines(view: schedule_write.SlotView) -> list[str]:
    """The 24-hour slot strip of the plan print: one cell per hour of the
    days the schedule runs, in its zone. Text only."""
    ruler = "".join(f"{hour:02d}    " for hour in range(0, 24, 3)).rstrip()
    cells = " ".join(SLOT_GLYPHS[slot["state"]] for slot in view.slots)
    return [
        STRIP_HEAD.format(zone=view.zone, days=schedule_write.days_words(view.days)),
        f"    {ruler}",
        f"    {cells}",
        STRIP_KEY,
    ]


def _wanted(
    on: bool | None, days: str | None, times: str | None, tz: str | None
) -> schedule_write.Wanted:
    try:
        return schedule_write.Wanted(
            on=on,
            days=schedule_write.parse_days(days) if days is not None else None,
            times=schedule_write.parse_times(times) if times is not None else None,
            zone=schedule_write.parse_zone(tz) if tz is not None else None,
        )
    except ValueError as exc:
        raise lookup.NotFound(UNANSWERED_SCHEDULE, str(exc)) from None


@schedule_app.command("set")
def set_schedule(
    ctx: typer.Context,
    scope: ScopeArgument,
    on: OnOption = None,
    days: DaysOption = None,
    times: TimesOption = None,
    tz: ZoneOption = None,
    schedule: ScheduleOption = None,
    workspace: lookup.WorkspaceOption = None,
    kind: lookup.TypeOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Change the schedule of a model or a run item, through the write gate."""
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    try:
        profile, name = lookup.parse(
            context, scope, noun="model or run item", command="fs schedule set"
        )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        wanted = _wanted(on, days, times, tz)
        # The plan's reads are counted once, by the gate (`calls_of`): the
        # search checks only its own item lists (#155 `plan_reads`).
        found = lookup.find(
            profile, name, workspace=workspace, wanted=_is_schedulable,
            noun="model or run item", kind=kind, plan_reads=0,
        )  # fmt: skip
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    write = schedule_write.ChangeSchedule(
        item_id=found.item_id,
        item=found.name,
        item_type=found.item_type,
        wanted=wanted,
        profile_zone=profile.zone,
        schedule_id=schedule or "",
    )

    def more_lines(plan: gate.Plan) -> list[str]:
        return strip_lines(write.view) if write.view is not None else []

    def more_json(plan: gate.Plan) -> dict[str, Any]:
        view = write.view
        if view is None:
            return {"slots": [], "collisions": []}
        return {"slots": view.slots, "collisions": view.collisions}

    code = cli_gate.run_write(
        write,
        gate.Target(profile, found.workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        more_lines=more_lines,
        more_json=more_json,
        plan_only=plan,
    )
    raise typer.Exit(code)
