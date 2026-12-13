"""Change a schedule (#78): `fs schedule set <client>/<item> ...`.

Two APIs, one write type:

- **A model**: the Power BI API "Datasets - Update Refresh Schedule In
  Group", a PATCH of `/v1.0/myorg/groups/{workspace}/datasets/{model}/
  refreshSchedule` with `{"value": {...}}`. Read back with "Get Refresh
  Schedule In Group". The API takes Windows zone ids. "A request that
  disables the refresh schedule should contain no other changes": `--off`
  sends `{"value": {"enabled": false}}` and nothing else. Any other change
  sends `enabled` only when the state changes, so a schedule that stays off
  gets its days, times and zone with no `enabled` key.
- **A run item**: the Fabric API "Job Scheduler". One schedule is changed by
  "Update Item Schedule", a PATCH of `/workspaces/{workspace}/items/{item}/
  jobs/{jobType}/schedules/{schedule}`. An item with no schedule gets one by
  "Create Item Schedule", a POST of the list path (no new verb). The list is
  read by "List Item Schedules".

The send step takes a PATCH on exactly these two path shapes, in the target
workspace, with the documented body keys only (`fabric/send.py`).

**Times** are on `:00` or `:30`, in the profile's time zone (`Profile.zone`)
unless `--tz` names another. A Pro workspace (no capacity) takes 8 scheduled
refreshes a day, a capacity 48: more is refused.

**A collision** is another model or run item of the same workspace that
starts in the same hour, on a day this schedule runs (the lock of #154). The
plan reads the schedule of each, up to `MAX_NEIGHBOURS`, and warns. The
24-hour slot strip of the CLI is drawn from `SlotView`.

`core/` reads no tenant itself: `read` is passed in.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fabricsensei.core import runs, writes
from fabricsensei.core.gate import (
    Change,
    Draft,
    GateRefused,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
    poll,
)
from fabricsensei.core.redact import redact_text
from fabricsensei.core.refresh import WINDOWS_ZONES
from fabricsensei.core.writes.refresh import PRO_WARNING, on_capacity

OPERATION_MODEL = "model.schedule"
OPERATION_ITEM = "item.schedule"

#: Why a schedule change was refused, as `unanswered` names it.
REFUSED_SCHEDULE = "schedule"
REFUSED_LIMIT = "limit"
REFUSED_ZONE = "zone"
REFUSED_SCHEDULES = "schedules"

#: The days, as the two APIs spell them and as `date.weekday()` counts them.
DAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)  # fmt: skip
EVERY_DAY = tuple(range(7))

#: A time on the half-hour grid.
_TIME = re.compile(r"(?P<hour>[01]\d|2[0-3]):(?P<minute>00|30)")

#: A schedule id from the tenant goes into a path: hex digits and dashes.
_SCHEDULE_ID = re.compile(r"[0-9A-Fa-f-]{8,64}")

#: IANA → the Windows zone id both APIs take. The inverse of
#: `core.refresh.WINDOWS_ZONES`, in the case the APIs document.
IANA_TO_WINDOWS: dict[str, str] = {
    "UTC": "UTC",
    "America/New_York": "Eastern Standard Time",
    "America/Chicago": "Central Standard Time",
    "America/Denver": "Mountain Standard Time",
    "America/Phoenix": "US Mountain Standard Time",
    "America/Los_Angeles": "Pacific Standard Time",
    "America/Anchorage": "Alaskan Standard Time",
    "Pacific/Honolulu": "Hawaiian Standard Time",
    "America/Halifax": "Atlantic Standard Time",
    "Europe/London": "GMT Standard Time",
    "Atlantic/Reykjavik": "Greenwich Standard Time",
    "Europe/Berlin": "W. Europe Standard Time",
    "Europe/Budapest": "Central Europe Standard Time",
    "Europe/Warsaw": "Central European Standard Time",
    "Europe/Paris": "Romance Standard Time",
    "Europe/Chisinau": "E. Europe Standard Time",
    "Europe/Kyiv": "FLE Standard Time",
    "Europe/Athens": "GTB Standard Time",
    "Europe/Moscow": "Russian Standard Time",
}

#: Scheduled refreshes a day: a Pro workspace (no capacity), a capacity.
PRO_LIMIT = 8
CAPACITY_LIMIT = 48

#: The most other items whose schedule the plan reads for collisions: one
#: call each, on the call budget. The rest are counted as not read.
MAX_NEIGHBOURS = 10

#: The reads of one plan besides the neighbours: a model reads its
#: schedule, its owner, the workspace and the item list; a run item its
#: schedule list and the item list.
MODEL_READS = 4
ITEM_READS = 2

#: A new run item schedule starts at the next midnight UTC (a start in the
#: past runs the job at once, the API says) and ends a year later.
NEW_SCHEDULE_DAYS = 365

#: How the verify reads the schedule back: a few short reads.
VERIFY_ATTEMPTS = 3
VERIFY_INTERVAL = 5.0

#: Every line a person sees from this write type.
DOES = "change the schedule of {item} ({word})"
STATE_ON = "on"
STATE_OFF = "off"
STATE_NONE = "no schedule"
ALL_DAYS = "every day"
NO_TIMES = "none"
EVERY = "every {minutes} minutes"
MONTHLY = "monthly"
OFF_ALONE = (
    "--off changes nothing else: drop --days, --times and --tz. Nothing was sent."
)
NOTHING_ASKED = (
    "name what to change: --on, --off, --days, --times or --tz. Nothing was sent."
)
NO_SCHEDULE_OFF = "{item} has no schedule — nothing to switch off."
NEEDS_TIMES = "{item} has no times to keep — pass --times. Nothing was sent."
BAD_TIME = (
    "invalid time {value!r}: times are HH:MM on :00 or :30, like 06:00,18:30."
)
BAD_DAY = "invalid day {value!r}: days are mon,tue,wed,thu,fri,sat,sun."
BAD_TZ = "invalid time zone {value!r}: expected an IANA name like America/New_York."
NO_WINDOWS_ZONE = (
    "the API takes a Windows zone id, and fs knows none for {zone} — pass "
    "--tz with one of: {known}. Nothing was sent."
)
OVER_LIMIT = (
    "{where} takes {limit} scheduled refreshes a day — the plan asks {count}. "
    "Nothing was sent."
)
PRO_WHERE = "a Pro workspace"
CAPACITY_WHERE = "a workspace on a capacity"
MANY_SCHEDULES = (
    "{item} has {count} schedules — pass --schedule <id>: {ids}."
)
NO_SUCH_SCHEDULE = "{item} has no schedule {schedule}."
LIST_CUT = (
    "the schedule list of {item} was cut after its first page — nothing was sent."
)
BAD_SCHEDULE_ID = "a schedule id of {item} is not an id — nothing was sent."
TZ_ALONE = (
    "--tz moves the real run time — pass --times with it. Nothing was sent."
)
TZ_NOT_WEEKLY = (
    "{item} runs on a {kind} schedule, which keeps its own zone here — pass "
    "--days and --times to make it a weekly one, or drop --tz. Nothing was sent."
)

WARN_COLLISION = "collision · {item} ({word}) starts in the same hour: {hours}"
WARN_UNREAD = "{count} neighbours not read — a collision can be hidden"
WARN_LIST_CUT = (
    "the item list was cut after its first page — a collision can be hidden"
)
WARN_ITEMS_UNREAD = "the item list could not be read — a collision can be hidden"
WARN_NEW = "a new schedule: it starts {start} UTC and ends {end} UTC"
WARN_ENDED = "this schedule ended {end} — it runs no more until its end moves"
WARN_PAST_START = "the start time is in the past — the tenant can start a run at once"
NO_ID_RETURNED = "schedule id not returned"

REACHES_MAIL = "{owner}: the model owner, who gets the refresh failure mail"
REACHES_NO_MAIL = "{owner}: the model owner (failure mail off)"
REACHES_OWNER = "{owner}: the model owner"
REACHES_ITEM = (
    "{owner}: the schedule owner now — the signed-in account becomes the owner"
)
REACHES_NEW = "the signed-in account: the owner of the new schedule"
OWNER_UNKNOWN = "unknown"

#: The states of one hour of the slot strip.
SLOT_FREE = "free"
SLOT_THIS = "this"
SLOT_OTHER = "other"
SLOT_COLLISION = "collision"


# -- the words ---------------------------------------------------------------


def days_words(days: Sequence[int]) -> str:
    """`Mon, Wed`, or `every day`."""
    if tuple(sorted(set(days))) == EVERY_DAY:
        return ALL_DAYS
    return ", ".join(DAY_NAMES[day][:3] for day in sorted(set(days))) or NO_TIMES


def times_words(times: Sequence[str]) -> str:
    return ", ".join(times) or NO_TIMES


def parse_days(text: str) -> tuple[int, ...]:
    """`mon,tue` (or the full names) as weekday numbers. `ValueError` with
    the line a person reads."""
    found: set[int] = set()
    for word in (part.strip() for part in text.split(",")):
        folded = word.casefold()
        matches = [
            at
            for at, name in enumerate(DAY_NAMES)
            if folded in (name.casefold(), name[:3].casefold())
        ]
        if not matches:
            raise ValueError(BAD_DAY.format(value=word))
        found.add(matches[0])
    return tuple(sorted(found))


def parse_times(text: str) -> tuple[str, ...]:
    """`06:00,18:30` as sorted `HH:MM`. Only `:00` and `:30`."""
    found: set[str] = set()
    for word in (part.strip() for part in text.split(",")):
        if not _TIME.fullmatch(word):
            raise ValueError(BAD_TIME.format(value=word))
        found.add(word)
    return tuple(sorted(found))


def parse_zone(text: str) -> str:
    """An IANA zone name this machine knows, as typed."""
    name = text.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(BAD_TZ.format(value=text)) from None
    return name


def iana_of(zone_id: Any) -> str:
    """A tenant zone id as an IANA name when fs can map it, else as it is."""
    name = str(zone_id or "").strip()
    mapped = WINDOWS_ZONES.get(name.casefold(), name)
    try:
        ZoneInfo(mapped)
    except (ZoneInfoNotFoundError, ValueError):
        return name
    return mapped


def _tz(name: str) -> tzinfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _hhmm(value: Any) -> str | None:
    text = str(value or "").strip()
    try:
        moment = time.fromisoformat(text)
    except ValueError:
        return None
    return moment.strftime("%H:%M")


def _days_of(values: Any) -> tuple[int, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return ()
    folded = {name.casefold(): at for at, name in enumerate(DAY_NAMES)}
    keys = (str(value).strip().casefold() for value in values)
    return tuple(sorted({folded[key] for key in keys if key in folded}))


def _times_of(values: Any) -> tuple[str, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return ()
    return tuple(sorted({t for v in values if (t := _hhmm(v))}))


def owner_text(value: Any, display_name: Any = None) -> str:
    """An owner as the v0.7 writes name one: the handle (the part of a
    sign-in name before `@`), else the display name, cut as tenant text is
    (`core.redact`). Never a whole email."""
    for candidate in (value, display_name):
        text = " ".join(str(candidate or "").split())[:120]
        local, at, _domain = text.partition("@")
        text = redact_text(local if at else text).strip()
        if text:
            return text
    return OWNER_UNKNOWN


# -- one schedule ------------------------------------------------------------


@dataclass(frozen=True)
class Slots:
    """One schedule, as fs compares it. `kind` is `weekly` (days and times,
    a daily schedule too), `cron` (every `interval` minutes) or `monthly`.
    `zone` is an IANA name when fs can map the tenant's id, else that id."""

    enabled: bool
    days: tuple[int, ...] = ()
    times: tuple[str, ...] = ()
    zone: str = ""
    kind: str = "weekly"
    interval: int | None = None

    @property
    def state(self) -> str:
        return STATE_ON if self.enabled else STATE_OFF

    def day_words(self) -> str:
        if self.kind == "cron":
            return ALL_DAYS
        if self.kind == "monthly":
            return MONTHLY
        return days_words(self.days)

    def time_words(self) -> str:
        if self.kind == "cron":
            return EVERY.format(minutes=self.interval)
        return times_words(self.times)

    def words(self) -> str:
        """`on · Mon, Wed · 06:00, 18:30 · America/New_York`."""
        return " · ".join(
            (self.state, self.day_words(), self.time_words(), self.zone_words())
        )

    def zone_words(self) -> str:
        """The zone as a plan row shows it. A zone fs cannot map is the
        tenant's text: cut as tenant text is, and kept short (the plan,
        `--json` and the journal show these words)."""
        zone = self.zone or "UTC"
        if _tz(zone) is None:
            zone = redact_text(" ".join(zone.split()))[:40]
        return zone


def model_slots(body: Any) -> Slots | None:
    """The answer of "Get Refresh Schedule In Group"."""
    if not isinstance(body, Mapping):
        return None
    return Slots(
        enabled=body.get("enabled") is True,
        days=_days_of(body.get("days")),
        times=_times_of(body.get("times")),
        zone=iana_of(body.get("localTimeZoneId")),
    )


def item_slots(row: Mapping[str, Any]) -> Slots:
    """One row of "List Item Schedules"."""
    config = row.get("configuration")
    config = config if isinstance(config, Mapping) else {}
    kind = str(config.get("type") or "").strip().casefold()
    zone = iana_of(config.get("localTimeZoneId"))
    enabled = row.get("enabled") is True
    if kind == "cron":
        interval = config.get("interval")
        minutes = interval if isinstance(interval, int) and interval > 0 else None
        return Slots(enabled, zone=zone, kind="cron", interval=minutes)
    if kind == "daily":
        return Slots(enabled, EVERY_DAY, _times_of(config.get("times")), zone)
    if kind == "weekly":
        days = _days_of(config.get("weekdays"))
        return Slots(enabled, days, _times_of(config.get("times")), zone)
    return Slots(enabled, zone=zone, kind="monthly")


def schedule_rows(payload: Any) -> list[Mapping[str, Any]]:
    return writes.rows_of(payload)


def schedule_moment(value: Any) -> datetime | None:
    """A `startDateTime` or an `endDateTime`, in UTC (the API's zone for
    both), or `None` when there is none to read."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def schedule_owner(row: Mapping[str, Any]) -> str:
    """The owner of one item schedule: its handle, else its display name."""
    owner = row.get("owner")
    owner = owner if isinstance(owner, Mapping) else {}
    details = owner.get("userDetails")
    upn = details.get("userPrincipalName") if isinstance(details, Mapping) else None
    return owner_text(upn, owner.get("displayName"))


# -- the hours of a week -----------------------------------------------------


def _dates(start: date) -> dict[int, date]:
    """The next 7 dates from `start`, by weekday."""
    days = [start + timedelta(days=n) for n in range(7)]
    return {day.weekday(): day for day in days}


def hours_in(slots: Slots, zone: str, today: date) -> set[tuple[int, int]]:
    """Every `(weekday, hour)` a schedule starts in, in `zone`, over the 7
    days from `today`. A monthly schedule, or a zone fs cannot read, starts
    in no hour it can state."""
    target = _tz(zone)
    source = _tz(slots.zone or "UTC")
    if target is None or source is None or not slots.enabled:
        return set()
    dates = _dates(today)
    found: set[tuple[int, int]] = set()
    if slots.kind == "weekly":
        for day in slots.days:
            for text in slots.times:
                moment = datetime.combine(
                    dates[day], time.fromisoformat(text), tzinfo=source
                ).astimezone(target)
                found.add((moment.weekday(), moment.hour))
    elif slots.kind == "cron" and slots.interval:
        if slots.interval <= 60:
            return {(day, hour) for day in EVERY_DAY for hour in range(24)}
        start = datetime.combine(today, time(), tzinfo=source)
        end = start + timedelta(days=7)
        step = timedelta(minutes=slots.interval)
        moment = start
        while moment < end:
            local = moment.astimezone(target)
            found.add((local.weekday(), local.hour))
            moment += step
    return found


def local_groups(slots: Slots, zone: str, today: date) -> list[dict[str, Any]]:
    """A weekly schedule in `zone`: one group per set of days, with the
    times of those days. The clock times of another zone can move to
    another day."""
    target = _tz(zone)
    source = _tz(slots.zone or "UTC")
    if slots.kind != "weekly" or target is None or source is None:
        return []
    dates = _dates(today)
    by_time: dict[str, set[int]] = {}
    for day in slots.days:
        for text in slots.times:
            moment = datetime.combine(
                dates[day], time.fromisoformat(text), tzinfo=source
            ).astimezone(target)
            by_time.setdefault(moment.strftime("%H:%M"), set()).add(moment.weekday())
    groups: dict[tuple[int, ...], list[str]] = {}
    for text in sorted(by_time):
        groups.setdefault(tuple(sorted(by_time[text])), []).append(text)
    return [
        {"days": [DAY_NAMES[day] for day in days], "times": times}
        for days, times in sorted(groups.items())
    ]


@dataclass(frozen=True)
class Neighbour:
    """Another item of the workspace, and the hours its schedules start in."""

    name: str
    word: str
    hours: frozenset[tuple[int, int]]


@dataclass
class SlotView:
    """What the slot strip shows: 24 hours of the days this schedule runs,
    in its zone, and the collisions."""

    zone: str
    days: tuple[int, ...]
    slots: list[dict[str, Any]] = field(default_factory=list)
    collisions: list[dict[str, Any]] = field(default_factory=list)


def slot_view(
    after: Slots, neighbours: Sequence[Neighbour], today: date
) -> SlotView:
    zone = after.zone or "UTC"
    ours = hours_in(after, zone, today) if after.kind == "weekly" else set()
    days = after.days if after.enabled and after.days else EVERY_DAY
    view = SlotView(zone=zone, days=tuple(days))
    for hour in range(24):
        mine = any((day, hour) in ours for day in days)
        names = sorted(
            {n.name for n in neighbours for day in days if (day, hour) in n.hours}
        )
        state = (
            SLOT_COLLISION if mine and names
            else SLOT_THIS if mine
            else SLOT_OTHER if names
            else SLOT_FREE
        )  # fmt: skip
        view.slots.append({"hour": f"{hour:02d}:00", "state": state, "items": names})
    for neighbour in neighbours:
        shared = sorted(ours & neighbour.hours)
        if not shared:
            continue
        hours = sorted({f"{hour:02d}:00" for _, hour in shared})
        view.collisions.append(
            {"item": neighbour.name, "type": neighbour.word, "hours": hours}
        )
    return view


def fleet_slots(
    items: Sequence[Neighbour],
) -> tuple[list[list[str]], list[str]]:
    """The slot grid of one workspace (`fs schedule list`): for each item,
    24 states (`free`, `this`, or `collision` when another item of the
    workspace starts in the same hour on the same day); for the workspace,
    24 states (`free`, `other` when one item starts then, `collision`)."""
    count: dict[tuple[int, int], int] = {}
    for item in items:
        for slot in item.hours:
            count[slot] = count.get(slot, 0) + 1
    rows = []
    for item in items:
        row = []
        for hour in range(24):
            mine = [slot for slot in item.hours if slot[1] == hour]
            row.append(
                SLOT_FREE if not mine
                else SLOT_COLLISION if any(count[slot] > 1 for slot in mine)
                else SLOT_THIS
            )  # fmt: skip
        rows.append(row)
    total = []
    for hour in range(24):
        seen = [n for (_, at), n in count.items() if at == hour]
        total.append(
            SLOT_FREE if not seen
            else SLOT_COLLISION if max(seen) > 1
            else SLOT_OTHER
        )  # fmt: skip
    return rows, total


# -- the write ---------------------------------------------------------------


@dataclass(frozen=True)
class Wanted:
    """What `fs schedule set` asks. `None` keeps the current value."""

    on: bool | None = None
    days: tuple[int, ...] | None = None
    times: tuple[str, ...] | None = None
    zone: str | None = None

    def asked(self) -> bool:
        return any(v is not None for v in (self.on, self.days, self.times, self.zone))

    def off_alone(self) -> bool:
        return self.on is False and self.days is None and self.times is None and (
            self.zone is None
        )


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ChangeSchedule:
    """Change the schedule of one model, or of one run item.

    `item_type` is the type of the Fabric item list. `profile_zone` is the
    zone of the profile, for times given with no `--tz`. `schedule_id` picks
    one of the schedules of a run item that has more than one."""

    item_id: str
    item: str
    item_type: str
    wanted: Wanted
    profile_zone: str = "UTC"
    schedule_id: str = ""
    now: Callable[[], datetime] = _now
    sleep: writes.Sleep = writes.real_sleep
    #: What the last plan saw, for the slot strip of the CLI.
    view: SlotView | None = field(default=None, compare=False)
    #: The reads the last plan made, for the budget check of the send
    #: (`calls`). `None` before any plan.
    plan_reads: int | None = field(default=None, compare=False)

    @property
    def is_model(self) -> bool:
        return runs.job_type(self.item_type) is None

    @property
    def operation(self) -> str:
        return OPERATION_MODEL if self.is_model else OPERATION_ITEM

    @property
    def job_type(self) -> str:
        return runs.job_type(self.item_type) or ""

    @property
    def params(self) -> dict[str, Any]:
        wanted = self.wanted
        return {
            "item_id": self.item_id,
            "item": self.item,
            "item_type": self.item_type,
            "job_type": self.job_type,
            "schedule_id": self.schedule_id,
            "on": wanted.on,
            "days": list(wanted.days) if wanted.days is not None else None,
            "times": list(wanted.times) if wanted.times is not None else None,
            "zone": wanted.zone,
            "profile_zone": self.profile_zone,
        }

    @property
    def name(self) -> str:
        return redact_text(self.item)

    @property
    def calls(self) -> int:
        """The most calls the rest of this run spends, at each stage
        (`core.gate.calls_of`, checked by `cli/gate.connect`):

        - before any plan: the most one plan reads (its own reads and up to
          `MAX_NEIGHBOURS` collision reads);
        - after a plan: the reads that plan made (the plan of the send reads
          the same paths, or the digest drifts), the send and the verify.

        v1.0 asked for two whole plans at the most before the first read
        (32 calls for a model), and refused a change that needed 13."""
        if self.plan_reads is None:
            return (MODEL_READS if self.is_model else ITEM_READS) + MAX_NEIGHBOURS
        return self.plan_reads + 1 + VERIFY_ATTEMPTS

    # -- reads ----------------------------------------------------------------

    def _model_path(self, workspace_id: str) -> str:
        return f"{writes.powerbi_model(workspace_id, self.item_id)}/refreshSchedule"

    def _list_path(self, workspace_id: str) -> str:
        item = writes.fabric_item(workspace_id, self.item_id)
        return f"{item}/jobs/{writes.seg(self.job_type)}/schedules"

    def _model_body(self, read: Reader, workspace_id: str) -> Mapping[str, Any]:
        """The refresh schedule of the model. A `404` is no schedule."""
        try:
            body = read(self._model_path(workspace_id))
        except GateRefused as exc:
            if exc.status == 404:
                return {}
            raise
        return body if isinstance(body, Mapping) else {}

    def _read_model(self, read: Reader, workspace_id: str) -> Slots | None:
        body = self._model_body(read, workspace_id)
        return model_slots(body) if body else None

    def _read_items(
        self, read: Reader, workspace_id: str
    ) -> list[Mapping[str, Any]]:
        payload = read(self._list_path(workspace_id))
        if isinstance(payload, Mapping) and (
            payload.get("continuationToken") or payload.get("continuationUri")
        ):
            raise GateRefused(REFUSED_SCHEDULES, LIST_CUT.format(item=self.name))
        return schedule_rows(payload)

    def _pick(self, rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
        """The one schedule of a run item this write changes, or `None` for
        an item with none."""
        ids = [str(row.get("id") or "") for row in rows]
        if not all(_SCHEDULE_ID.fullmatch(one) for one in ids):
            raise GateRefused(REFUSED_SCHEDULES, BAD_SCHEDULE_ID.format(item=self.name))
        if self.schedule_id:
            for row, one in zip(rows, ids, strict=True):
                if one.casefold() == self.schedule_id.casefold():
                    return row
            raise GateRefused(
                REFUSED_SCHEDULES,
                NO_SUCH_SCHEDULE.format(item=self.name, schedule=self.schedule_id),
            )
        if len(rows) > 1:
            raise GateRefused(
                REFUSED_SCHEDULES,
                MANY_SCHEDULES.format(
                    item=self.name, count=len(rows), ids=", ".join(ids)
                ),
            )
        return rows[0] if rows else None

    def _neighbours(
        self, read: Reader, workspace_id: str, today: date, zone: str
    ) -> tuple[list[Neighbour], list[str]]:
        """The other models and run items of the workspace, each with the
        hours its schedules start in, in `zone`. A schedule that could not
        be read is counted, never guessed: a `403`, a failed read, an item
        past `MAX_NEIGHBOURS`, a list cut after its first page. Only a model
        that answers `404` has no schedule."""
        try:
            listing = read(f"/workspaces/{writes.seg(workspace_id)}/items")
        except GateRefused:
            return [], [WARN_ITEMS_UNREAD]
        notes: list[str] = []
        if isinstance(listing, Mapping) and (
            listing.get("continuationToken") or listing.get("continuationUri")
        ):
            notes.append(WARN_LIST_CUT)
        others = [
            row
            for row in writes.rows_of(listing)
            if str(row.get("id") or "") != self.item_id
            and (
                runs.is_run_item(row.get("type"))
                or str(row.get("type") or "").casefold() == "semanticmodel"
            )
        ]
        found: list[Neighbour] = []
        unread = max(len(others) - MAX_NEIGHBOURS, 0)
        for row in others[:MAX_NEIGHBOURS]:
            other_id = str(row.get("id") or "")
            kind = row.get("type")
            try:
                if runs.is_run_item(kind):
                    item = writes.fabric_item(workspace_id, other_id)
                    job = writes.seg(runs.job_type(kind) or "")
                    slots = [
                        item_slots(one)
                        for one in writes.rows_of(read(f"{item}/jobs/{job}/schedules"))
                    ]
                else:
                    path = writes.powerbi_model(workspace_id, other_id)
                    one = model_slots(read(f"{path}/refreshSchedule"))
                    slots = [one] if one is not None else []
            except GateRefused as exc:
                if not (exc.status == 404 and not runs.is_run_item(kind)):
                    unread += 1
                continue
            hours: set[tuple[int, int]] = set()
            for one in slots:
                hours |= hours_in(one, zone, today)
            if hours:
                found.append(
                    Neighbour(
                        redact_text(str(row.get("displayName") or other_id)),
                        runs.type_word(kind),
                        frozenset(hours),
                    )
                )
        if unread:
            notes.append(WARN_UNREAD.format(count=unread))
        return found, notes

    def _owner(self, read: Reader, workspace_id: str) -> str:
        try:
            body = read(writes.powerbi_model(workspace_id, self.item_id))
        except GateRefused:
            return OWNER_UNKNOWN
        owner = body.get("configuredBy") if isinstance(body, Mapping) else None
        return owner_text(owner)

    # -- the plan -------------------------------------------------------------

    def _after(self, current: Slots | None) -> Slots:
        wanted = self.wanted
        if not wanted.asked():
            raise GateRefused(REFUSED_SCHEDULE, NOTHING_ASKED)
        if wanted.on is False and not wanted.off_alone():
            raise GateRefused(REFUSED_SCHEDULE, OFF_ALONE)
        if wanted.off_alone():
            if current is None:
                raise GateRefused(
                    REFUSED_SCHEDULE, NO_SCHEDULE_OFF.format(item=self.name)
                )
            return Slots(
                False, current.days, current.times, current.zone, current.kind,
                current.interval,
            )  # fmt: skip
        enabled = wanted.on if wanted.on is not None else (
            current.enabled if current is not None else True
        )
        reshaped = wanted.days is not None or wanted.times is not None
        if (
            wanted.zone is not None
            and current is not None
            and current.kind != "weekly"
            and not reshaped
        ):
            raise GateRefused(
                REFUSED_SCHEDULE,
                TZ_NOT_WEEKLY.format(item=self.name, kind=current.kind),
            )
        if wanted.zone is not None and wanted.times is None:
            raise GateRefused(REFUSED_ZONE, TZ_ALONE)
        if current is not None and current.kind != "weekly" and not reshaped:
            return Slots(
                enabled, current.days, current.times, current.zone, current.kind,
                current.interval,
            )  # fmt: skip
        weekly = current if current is not None and current.kind == "weekly" else None
        days = wanted.days or (weekly.days if weekly and weekly.days else EVERY_DAY)
        times = wanted.times or (weekly.times if weekly else ())
        if not times:
            raise GateRefused(REFUSED_SCHEDULE, NEEDS_TIMES.format(item=self.name))
        if wanted.zone:
            zone = wanted.zone
        elif wanted.times is not None or weekly is None:
            zone = self.profile_zone
        else:
            zone = weekly.zone
        return Slots(enabled, tuple(days), tuple(times), zone)

    def _zone_id(self, after: Slots, current: Slots | None) -> str:
        """The Windows id of the zone to send."""
        known = IANA_TO_WINDOWS.get(after.zone)
        if known:
            return known
        if current is not None and after.zone == current.zone and after.zone:
            return after.zone  # the tenant's own id, sent back as it was
        raise GateRefused(
            REFUSED_ZONE,
            NO_WINDOWS_ZONE.format(
                zone=after.zone_words(), known=", ".join(sorted(IANA_TO_WINDOWS))
            ),
        )

    def _changes(self, before: Slots | None, after: Slots) -> tuple[Change, ...]:
        def side(slots: Slots | None) -> tuple[str, str, str, str]:
            if slots is None:
                return (STATE_NONE, NO_TIMES, NO_TIMES, NO_TIMES)
            return (
                slots.state, slots.day_words(), slots.time_words(), slots.zone_words()
            )

        old, new = side(before), side(after)
        return tuple(
            Change(what, old[at], new[at])
            for at, what in enumerate(("state", "days", "times", "zone"))
        )

    def plan(self, target: Target, read: Reader) -> Draft:
        """The plan, with its reads counted for the budget check of the
        send (`calls`)."""
        reads = 0

        def counted(path: str) -> Any:
            nonlocal reads
            reads += 1
            return read(path)

        try:
            return self._plan(target, counted)
        finally:
            self.plan_reads = reads

    def _plan(self, target: Target, read: Reader) -> Draft:
        workspace_id = target.workspace_id
        today = self.now().astimezone(UTC).date()
        warnings: list[str] = []
        if self.is_model:
            body = self._model_body(read, workspace_id)
            current = model_slots(body) if body else None
            after = self._after(current)
            notify = str(body.get("notifyOption") or "")
            request, reaches = self._model_request(read, target, current, after, notify)
            capacity = on_capacity(read, workspace_id)
            limit = CAPACITY_LIMIT if capacity else PRO_LIMIT
            if after.enabled and len(after.times) > limit:
                raise GateRefused(
                    REFUSED_LIMIT,
                    OVER_LIMIT.format(
                        where=CAPACITY_WHERE if capacity else PRO_WHERE,
                        limit=limit,
                        count=len(after.times),
                    ),
                )
            if not capacity:
                warnings.append(PRO_WARNING)
            revision = current.words() if current else ""
            picked = ""
        else:
            row = self._pick(self._read_items(read, workspace_id))
            current = item_slots(row) if row is not None else None
            after = self._after(current)
            request, reaches, more = self._item_request(target, row, current, after)
            warnings += more
            revision = f"{row.get('id')}:{current.words()}" if row and current else ""
            picked = str(row.get("id") or "") if row is not None else ""
        neighbours: list[Neighbour] = []
        if after.enabled and after.kind == "weekly":
            neighbours, notes = self._neighbours(read, workspace_id, today, after.zone)
            warnings += notes
        view = slot_view(after, neighbours, today)
        self.view = view
        warnings += [
            WARN_COLLISION.format(
                item=hit["item"], word=hit["type"], hours=", ".join(hit["hours"])
            )
            for hit in view.collisions
        ]
        return Draft(
            does=DOES.format(item=self.name, word=runs.type_word(self.item_type)),
            changes=self._changes(current, after),
            requests=(request,),
            postconditions={"schedule": after.words(), "schedule_id": picked},
            revision=revision,
            warnings=tuple(warnings),
            reaches=reaches,
        )

    def _model_request(
        self,
        read: Reader,
        target: Target,
        current: Slots | None,
        after: Slots,
        notify: str,
    ) -> tuple[WriteRequest, str]:
        workspace_id = target.workspace_id
        if self.wanted.off_alone():
            value: dict[str, Any] = {"enabled": False}
        else:
            value = {
                "days": [DAY_NAMES[day] for day in after.days],
                "times": list(after.times),
                "localTimeZoneId": self._zone_id(after, current),
            }
            # `enabled` goes only when the state changes: `false` with days or
            # times is refused (400) by the rule in the module docstring.
            if current is None or current.enabled != after.enabled:
                value["enabled"] = after.enabled
        owner = self._owner(read, workspace_id)
        if notify == "MailOnFailure":
            reaches = REACHES_MAIL.format(owner=owner)
        elif notify == "NoNotification":
            reaches = REACHES_NO_MAIL.format(owner=owner)
        else:
            reaches = REACHES_OWNER.format(owner=owner)
        path = self._model_path(workspace_id)
        return WriteRequest("PATCH", path, {"value": value}), reaches

    def _item_request(
        self,
        target: Target,
        row: Mapping[str, Any] | None,
        current: Slots | None,
        after: Slots,
    ) -> tuple[WriteRequest, str, list[str]]:
        workspace_id = target.workspace_id
        warnings: list[str] = []
        config = row.get("configuration") if row is not None else None
        config = dict(config) if isinstance(config, Mapping) else {}
        if current is not None and (
            self.wanted.off_alone() or (after.kind != "weekly")
        ):
            body: dict[str, Any] = {"enabled": after.enabled, "configuration": config}
        else:
            shaped: dict[str, Any] = {
                "type": "Daily" if after.days == EVERY_DAY else "Weekly",
                "times": list(after.times),
                "localTimeZoneId": self._zone_id(after, current),
            }
            if after.days != EVERY_DAY:
                shaped["weekdays"] = [DAY_NAMES[day] for day in after.days]
            if row is None:
                start = datetime.combine(
                    self.now().astimezone(UTC).date() + timedelta(days=1), time(),
                    tzinfo=UTC,
                )  # fmt: skip
                end = start + timedelta(days=NEW_SCHEDULE_DAYS)
                shaped["startDateTime"] = _stamp(start)
                shaped["endDateTime"] = _stamp(end)
                warnings.append(
                    WARN_NEW.format(
                        start=start.strftime("%Y-%m-%d %H:%M"),
                        end=end.strftime("%Y-%m-%d %H:%M"),
                    )
                )
            else:
                for key in ("startDateTime", "endDateTime"):
                    if config.get(key):
                        shaped[key] = config[key]
            body = {"enabled": after.enabled, "configuration": shaped}
        if row is not None and isinstance(row.get("executionData"), Mapping):
            body["executionData"] = row["executionData"]
        if row is None:
            path = self._list_path(workspace_id)
            return WriteRequest("POST", path, body), REACHES_NEW, warnings
        start = self._past(config, "startDateTime")
        if start is not None:
            warnings.append(WARN_PAST_START)
        end = self._past(config, "endDateTime")
        if end is not None:
            warnings.append(WARN_ENDED.format(end=end.strftime("%Y-%m-%d")))
        path = f"{self._list_path(workspace_id)}/{writes.seg(row.get('id'))}"
        return (
            WriteRequest("PATCH", path, body),
            REACHES_ITEM.format(owner=schedule_owner(row)),
            warnings,
        )

    def _past(self, config: Mapping[str, Any], key: str) -> datetime | None:
        """The start or the end of a schedule when it is in the past."""
        moment = schedule_moment(config.get(key))
        return moment if moment is not None and moment < self.now() else None

    # -- the verify -----------------------------------------------------------

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        """The schedule, read back, is the planned one. A few short reads:
        the tenant can answer the old schedule just after the change."""
        workspace_id = plan.target.workspace_id
        wanted = str(plan.draft.postconditions.get("schedule", ""))
        # A run item: the schedule the PATCH named, or the one id the POST
        # answered with. Never "any schedule that matches": a schedule made
        # by someone else at the same moment is not this write's.
        one = str(plan.draft.postconditions.get("schedule_id", ""))
        if not self.is_model and not one:
            made = sent[0].body if sent and isinstance(sent[0].body, Mapping) else {}
            one = str(made.get("id") or "")
            if not _SCHEDULE_ID.fullmatch(one):
                return [NO_ID_RETURNED]

        def seen() -> str | None:
            if self.is_model:
                slots = self._read_model(read, workspace_id)
                found = [slots] if slots is not None else []
            else:
                rows = [
                    row
                    for row in self._read_items(read, workspace_id)
                    if str(row.get("id") or "").casefold() == one.casefold()
                ]
                found = [item_slots(row) for row in rows]
            return "yes" if any(s.words() == wanted for s in found) else None

        got = poll(
            writes.patient(seen, self.sleep),
            attempts=VERIFY_ATTEMPTS,
            interval=VERIFY_INTERVAL,
            sleep=self.sleep,
        )
        return [] if got else [f"the schedule reads {wanted}"]
