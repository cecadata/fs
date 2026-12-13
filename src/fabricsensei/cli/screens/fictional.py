"""The fictional fleet as Radar's estate (`core/demo.py`, ADR 0003 §1).

`FS_PROTOTYPE_FICTIONAL=1` opens the real Radar screen on a fleet that belongs
to nobody, so a person sees every state of a model and of a run item with no
tenant. This module turns the words of `core/demo.py` (`06:02`, `4m 12s`,
`tomorrow 05:00`) into the values the screen draws: a history, a schedule and
a row for each item.

**Nothing here reads a tenant, a file or the keychain.** The estate has no
profile behind it, so the screen has nothing to read with.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from fabricsensei.cli.status import ago
from fabricsensei.cli.tokens import NONE_DASH
from fabricsensei.core import board, demo, radar
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    STATE_UNKNOWN,
    RefreshHealth,
    RefreshRun,
)
from fabricsensei.core.runs import summarize_runs
from fabricsensei.core.writes.access import Assignment

_STATE = {
    demo.OK: STATE_OK,
    demo.FAIL: STATE_FAILED,
    demo.WARN: STATE_UNKNOWN,
    demo.RUNNING: STATE_RUNNING,
}

#: The steps of a duration trend in `core/demo.py`, lowest to highest.
_LEVELS = "▁▂▃▄▅▆▇█"

_CLOCK = re.compile(r"(\d{1,2}):(\d{2})$")
_DAYS_AGO = re.compile(r"(\d+) d ago")
_TOOK = re.compile(r"(\d+)m (\d+)s")

EVERY_DAY = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

#: The names of the reports on a model, in the order they are made up.
_REPORTS = ("Overview", "Detail", "Trends", "Board")


def _moment(text: str, now: datetime) -> datetime | None:
    """`06:02`, `yesterday` or `3 d ago` as a moment before `now`."""
    if text == "yesterday":
        return now - timedelta(days=1)
    days = _DAYS_AGO.fullmatch(text)
    if days:
        return now - timedelta(days=int(days[1]))
    clock = _CLOCK.search(text)
    if clock is None:
        return None
    moment = now.astimezone().replace(
        hour=int(clock[1]), minute=int(clock[2]), second=0, microsecond=0
    )
    return moment if moment <= now else moment - timedelta(days=1)


def _seconds(text: str) -> float | None:
    """`4m 12s` in seconds, or `None` for a run with no length."""
    found = _TOOK.fullmatch(text)
    return int(found[1]) * 60.0 + int(found[2]) if found else None


def _durations(trend: str, last: float | None) -> tuple[float, ...]:
    """A duration trend as seconds, with its newest step at `last`."""
    levels = [_LEVELS.index(step) + 1 for step in trend if step in _LEVELS]
    if not levels:
        return ()
    unit = (last or 60.0 * levels[-1]) / levels[-1]
    return tuple(unit * level for level in levels)


def health(item: demo.Item, now: datetime) -> RefreshHealth:
    """The history of one fictional item, in the type a real one has."""
    if item.state == demo.NEVER:
        return summarize_runs(())
    if item.state == demo.OFF:
        off = RefreshRun(id="1", state=STATE_DISABLED, start_utc=now, end_utc=now)
        return RefreshHealth(latest=off, states=(STATE_DISABLED,), runs=1)
    state = _STATE[item.state]
    when, took = _moment(item.when, now), _seconds(item.took)
    running = state == STATE_RUNNING
    start = when
    if when is not None and took is not None and not running:
        start = when - timedelta(seconds=took)
    latest = RefreshRun(
        id="1",
        state=state,
        refresh_type="Scheduled",
        start_utc=start,
        end_utc=None if running else when,
        error=item.failure,
    )
    durations = _durations(item.runs, took)
    earlier = (STATE_OK,) * max(0, len(durations) - (0 if running else 1))
    return RefreshHealth(
        latest=latest,
        durations=durations,
        states=(*earlier, state),
        runs=len(earlier) + 1,
    )


def schedule(item: demo.Item) -> Sequence[Mapping[str, Any]] | None:
    """The schedule of one fictional item, in the shape its API returns.

    `None` is a schedule nobody could read, and `[]` is a run item with no
    schedule at all.
    """
    if item.next == "schedule off":
        return [{"enabled": False}]
    if item.next == "no schedule":
        return []
    clock = _CLOCK.search(item.next)
    if clock is None:
        return None
    slot = f"{int(clock[1]):02d}:{clock[2]}"
    if item.is_run:
        config = {"type": "Daily", "times": [slot], "localTimeZoneId": "UTC"}
        return [{"enabled": True, "configuration": config}]
    return [
        {
            "enabled": True,
            "days": list(EVERY_DAY),
            "times": [slot],
            "localTimeZoneId": "UTC",
        }
    ]


def _slug(*parts: str) -> str:
    return "-".join(board.fold(part).replace(" ", "-") for part in parts)


def fictional_fleet(
    now: datetime,
) -> tuple[radar.Estate, dict[str, Sequence[Mapping[str, Any]] | None]]:
    """The fleet of `core/demo.py` as an estate, and the schedule of each
    item by its key."""
    schedules: dict[str, Sequence[Mapping[str, Any]] | None] = {}
    clients = []
    for client in demo.FLEET:
        spaces = []
        for space in client.workspaces:
            workspace_id = _slug("fictional", client.name, space.name)
            parts: dict[bool, list[radar.Model]] = {False: [], True: []}
            reports = 0
            for item in space.items:
                if not (item.is_model or item.is_run):
                    continue
                history = health(item, now)
                owner = item.owner if item.owner not in ("", NONE_DASH) else None
                row = board.ItemRow(
                    name=item.name,
                    type=item.type,
                    item_id=_slug(item.type, item.name),
                    workspace=space.name,
                    workspace_id=workspace_id,
                    profile=client.name,
                    state=history.state if history.latest else None,
                    ago=ago(history.when),
                    owner=owner,
                )
                on_model = tuple(
                    board.ItemRow(
                        name=f"{item.name} {word}",
                        type=board.TYPE_REPORT,
                        item_id=_slug("report", item.name, word),
                        workspace=space.name,
                        workspace_id=workspace_id,
                        dataset_id=row.item_id,
                    )
                    for word in _REPORTS[: item.reports]
                )
                reports += len(on_model)
                model = radar.Model(
                    client=client.name,
                    row=row,
                    health=history,
                    reports=on_model,
                    # The owner itself when there is no drift to show.
                    expected_owner=client.account if item.owner_drift else owner or "",
                )
                parts[item.is_run].append(model)
                schedules[model.key] = schedule(item)
            spaces.append(
                radar.Space(
                    name=space.name,
                    id=workspace_id,
                    models=tuple(parts[False]),
                    reports=reports,
                    status=radar.LOADED,
                    checked=now,
                    runs=tuple(parts[True]),
                )
            )
        clients.append(
            radar.Client(
                name=client.name,
                account=client.account,
                read_only=client.read_only,
                spaces=tuple(spaces),
            )
        )
    return radar.Estate(tuple(clients)), schedules


# -- the access picker (#154) ---------------------------------------------

#: The members of every fictional workspace: one admin, so the picker shows
#: its row dim, `last admin`. Made-up names and all-`a` ids.
_MEMBERS = (
    ("Ana Admin", "User", "Admin"),
    ("Data Team", "Group", "Member"),
    ("Nightly Loader", "ServicePrincipal", "Contributor"),
    ("Ben Viewer", "User", "Viewer"),
)


def fictional_access(client: str, workspace: str) -> tuple[Assignment, ...]:
    """The role assignments of one fictional workspace. No read."""
    return tuple(
        Assignment(
            id=f"aaaaaaaa-aaaa-aaaa-aaaa-00000000a00{n}",
            principal_id=f"aaaaaaaa-aaaa-aaaa-aaaa-00000000a00{n}",
            name=name,
            kind=kind,
            role=role,
        )
        for n, (name, kind, role) in enumerate(_MEMBERS, start=1)
    )
