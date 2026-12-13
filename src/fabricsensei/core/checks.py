"""Radar checks — what a check asks about, and when each tenant is due (ADR 0004 §6).

One speed, and each check asks only about what can have changed:

- **A check** reads each watched workspace's lists, then only the models whose
  schedule fired since the last check, or that were running at it.
- **A running model** is read on its own every 60 s until it ends.
- **A full check** reads every model's history. It runs every 4 hours and on
  `R`, and finds what a schedule does not explain: a manual refresh in the
  portal, a refresh started by an API.
- **Tenants are spread** across the interval, one at a time, so a screen that
  watches ten clients never asks all ten tenants in the same minute.

Pure planning, plus one clock in local state: nothing here reads a tenant.
The clock is one `meta` row per profile, so a new session knows when each
tenant was last checked and does not start with a full check of everything.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from fabricsensei.core.budget import RESERVE
from fabricsensei.core.radar import RUNNING, Space
from fabricsensei.core.refresh import next_scheduled
from fabricsensei.core.runs import next_run
from fabricsensei.core.state import state

#: The one speed, in minutes, when the operator never set one.
DEFAULT_MINUTES = 30

#: How often a running model is read. Not a setting (ADR 0004 §6).
RUNNING_EVERY = timedelta(seconds=60)

#: How often a check is a full check, whatever the interval.
FULL_EVERY = timedelta(hours=4)

#: The narrowest spread between two tenants' checks.
MIN_GAP = timedelta(seconds=60)

#: How far a check looks back past the last one for a fired schedule. A
#: scheduled refresh often starts minutes after its slot, so a check that ran
#: just after the slot saw the old run. The next check asks once more.
SLACK = timedelta(minutes=15)

#: Calls a check keeps in hand for the rest of `fs` (`cli.watch.BUDGET_FLOOR`).
#: The REST client holds its retries and its next pages at the same number.
FLOOR = RESERVE

#: Schedules one check may read that this machine never saw. Spread over every
#: check, so the first full check of a big tenant does not spend its window on
#: schedules, and a diff check learns when new models fire.
SCHEDULE_READS = 10

#: How long a model that answered "no schedule" is not asked again. A `404` or
#: a `403` is not cached by the REST client, so without this every check would
#: ask again about every model with no schedule.
NO_SCHEDULE_FOR = timedelta(days=7)

#: What a full check assumes for a workspace this machine never listed.
UNSEEN_MODELS = 40

CHECK, FULL = "check", "full"


# -- what a check asks about ----------------------------------------------


def fired(
    schedule: Sequence[Mapping[str, Any]] | None, since: datetime, until: datetime
) -> bool:
    """Whether a schedule has a slot in `(since, until]`.

    An unknown schedule has no slot that can be stated, so it never fires here.
    The full check is what reads a model like that.
    """
    if not schedule:
        return False
    slot = next_scheduled(schedule, now=since)
    return slot is not None and slot <= until


def run_fired(
    schedules: Sequence[Mapping[str, Any]] | None, since: datetime, until: datetime
) -> bool:
    """`fired` for a run item: its job schedules have a slot in `(since, until]`."""
    if not schedules:
        return False
    slot = next_run(schedules, now=since)
    return slot is not None and slot <= until


def due(
    space: Space,
    schedules: Mapping[str, Sequence[Mapping[str, Any]] | None],
    now: datetime,
) -> list[str]:
    """The item ids a check asks about in one workspace: models, then run items.

    Running at the last check, or a schedule slot since it (less `SLACK`). A
    workspace this machine never checked has no "since", so every item is due.

    A run item with no known history is due too: the budget held its read, the
    tenant refused it, or this machine never read it. An open never reads one
    (`Space.unseen` counts models only), so the check does.
    """
    if space.checked is None:
        return [item.row.item_id for item in space.items]
    since = space.checked - SLACK
    return [
        item.row.item_id
        for item in space.items
        if item.state == RUNNING
        or (item.is_run and item.health is None)
        or (run_fired if item.is_run else fired)(
            schedules.get(item.row.item_id), since, now
        )
    ]


def cost(spaces: int, histories: int) -> int:
    """Calls one check spends: items, owners and reports per workspace, plus
    one per history it asks for."""
    return spaces * 3 + histories


def keep(spaces: int, models: int, *, lists: int = 2) -> int:
    """Calls a read of run items leaves in the budget of one client.

    The one keep rule. The reserve, and one more read of the client's models:
    `lists` calls for each workspace, and one history for each model. Blip and
    the sweep list a workspace in 2 calls (the items and the owners). A Radar
    check lists it in 3. Blip, the sweep and Radar stop their run item reads
    here, so no model loses a call to a run item.
    """
    return FLOOR + lists * spaces + models


def fit(
    ids: Sequence[str], first: Sequence[str], calls: int, now: datetime
) -> list[str]:
    """The histories a full check reads when the window cannot hold them all.

    `first` (the models a check would ask about anyway) come first. The rest
    turn with each 4-hour window, so a tenant too big for one window is still
    read end to end over a few of them, and never the same tail left out.
    """
    if len(ids) <= calls:
        return list(ids)
    head = [i for i in first if i in ids][:calls]
    rest = [i for i in ids if i not in head]
    room = calls - len(head)
    if room <= 0 or not rest:
        return head
    turn = int(now.timestamp() // FULL_EVERY.total_seconds())
    start = (turn * room) % len(rest)
    return head + (rest[start:] + rest[:start])[:room]


# -- when each tenant is due ----------------------------------------------


def interval(minutes: int | None) -> timedelta:
    """The one speed, floored at a minute."""
    return timedelta(minutes=max(1, int(minutes or DEFAULT_MINUTES)))


def gap(tenants: int, every: timedelta) -> timedelta:
    """The spread between two tenants' checks: the interval shared out."""
    if tenants <= 1:
        return every
    return max(MIN_GAP, every / tenants)


def schedule(
    names: Sequence[str],
    last: Mapping[str, datetime | None],
    now: datetime,
    every: timedelta,
) -> dict[str, datetime]:
    """When each tenant's next check starts, spread across the interval.

    Opening a screen starts no check (ADR 0004 §6): the soonest slot is one gap
    from now. A tenant checked recently waits out its interval. The slots are
    then pushed apart, in order, so no two tenants share a gap.
    """
    step = gap(len(names), every)
    wanted = []
    for n, name in enumerate(names):
        soonest = now + step * (n + 1)
        seen = last.get(name)
        wanted.append((max(soonest, seen + every) if seen else soonest, n, name))
    out: dict[str, datetime] = {}
    previous: datetime | None = None
    for when, _, name in sorted(wanted):
        if previous is not None and when < previous + step:
            when = previous + step
        out[name] = when
        previous = when
    return out


def next_slot(
    name: str, planned: Mapping[str, datetime], now: datetime, every: timedelta
) -> datetime:
    """When one tenant is next due after a check, kept a gap from the rest."""
    step = gap(len(planned), every)
    when = now + every
    others = sorted(t for n, t in planned.items() if n != name)
    for other in others:
        if abs(when - other) < step:
            when = other + step
    return when


def catch_up(
    planned: Mapping[str, datetime], name: str, now: datetime, every: timedelta
) -> dict[str, datetime]:
    """The plan with every other overdue tenant spread out again.

    After a laptop sleeps, every slot is in the past. Without this the screen
    would check each tenant on the next tick after the last one, all inside a
    few minutes.
    """
    step = gap(len(planned), every)
    out = dict(planned)
    late = sorted((t, n) for n, t in planned.items() if n != name and t <= now)
    for k, (_, other) in enumerate(late, start=1):
        out[other] = now + step * k
    return out


def full_due(last_full: datetime | None, now: datetime) -> bool:
    return last_full is None or now - last_full >= FULL_EVERY


# -- the clock in local state ---------------------------------------------


def _key(profile: str, kind: str) -> str:
    return f"radar.{kind}.{profile}"


def last(profile: str, kind: str) -> datetime | None:
    """When this profile's last check (or full check) started, or `None`."""
    with state() as connection:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = ?", (_key(profile, kind),)
        ).fetchone()
    if row is None:
        return None
    try:
        moment = datetime.fromisoformat(str(row["value"]))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _none_prefix(profile: str) -> str:
    return f"radar.noschedule.{profile}/"


def unscheduled(profile: str, now: datetime) -> set[tuple[str, str]]:
    """Models that answered "no schedule" in the last `NO_SCHEDULE_FOR`.

    Each is a (workspace id, model id) pair: an id is only unique inside its
    workspace. An entry kept before the key held the workspace matches nothing.
    """
    prefix = _none_prefix(profile)
    with state() as connection:
        rows = connection.execute(
            "SELECT key, value FROM meta WHERE key >= ? AND key < ?",
            (prefix, prefix + "￿"),
        ).fetchall()
    out: set[tuple[str, str]] = set()
    for row in rows:
        workspace_id, slash, item_id = str(row["key"])[len(prefix) :].partition("/")
        if not slash:
            continue
        try:
            when = datetime.fromisoformat(str(row["value"]))
        except ValueError:
            continue
        if now - when.astimezone(UTC) < NO_SCHEDULE_FOR:
            out.add((workspace_id, item_id))
    return out


def mark_unscheduled(
    profile: str, workspace_id: str, item_id: str, now: datetime
) -> None:
    """Keep that a model has no schedule this account can read."""
    key = f"{_none_prefix(profile)}{workspace_id}/{item_id}"
    with state() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, now.astimezone(UTC).isoformat()),
        )
        connection.commit()


def forget_unscheduled(profile: str, workspace_id: str) -> None:
    """Drop every "no schedule" kept for one workspace, so each is asked again."""
    prefix = f"{_none_prefix(profile)}{workspace_id}/"
    with state() as connection:
        connection.execute(
            "DELETE FROM meta WHERE key >= ? AND key < ?", (prefix, prefix + "￿")
        )
        connection.commit()


def record(profile: str, kind: str, when: datetime) -> None:
    """Keep when this profile's check started. A full check is also a check."""
    kinds = (CHECK, FULL) if kind == FULL else (CHECK,)
    with state() as connection:
        for each in kinds:
            connection.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (_key(profile, each), when.astimezone(UTC).isoformat()),
            )
        connection.commit()
