"""Run items — what the job history of a Fabric item says (ADR 0004 §4).

Pure logic (ADR §2): nothing here opens a socket. `fabric.estate` hands this
module the rows of the Fabric job-instances list and of the job schedules, and
this module decides what they mean.

A run item is an item that runs a job: a notebook, a pipeline, a Dataflow Gen2,
a Spark job definition, a copy job. Each gets the facts a semantic model has,
in the same types: one job instance is a `RefreshRun`, and a history is a
`RefreshHealth`. So one row shape and one pane serve a model and a run item.

**Reading history is not starting a job.** Nothing here, and nothing that calls
it, starts or cancels a job. The two calls are GETs.

**A status this version does not know is `unknown`, never `ok`.** The same rule
the refresh history has.

**An item that never ran has its own state.** `no_runs` is an answer: the
history was read and it is empty. It is not `ok`, and it is not `unknown`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fabricsensei.core.inventory import normalize_name
from fabricsensei.core.refresh import (
    _SEARCH_DAYS,
    STATE_FAILED,
    STATE_NO_RUNS,
    STATE_OK,
    STATE_RUNNING,
    STATE_UNKNOWN,
    WINDOWS_ZONES,
    RefreshHealth,
    RefreshRun,
    _moment,
    _slot_days,
    _slot_times,
    describe_error,
    newest_first,
    summarize,
)

TYPE_NOTEBOOK = "Notebook"
TYPE_PIPELINE = "DataPipeline"
TYPE_DATAFLOW = "Dataflow"
TYPE_SPARK_JOB = "SparkJobDefinition"
TYPE_COPY_JOB = "CopyJob"

#: Item type → the job type its schedules are filed under. The type strings are
#: the ones the Fabric item list returns. The job types are from the documented
#: API, not from a tenant: #143 checks them on one.
JOB_TYPES: dict[str, str] = {
    TYPE_NOTEBOOK: "RunNotebook",
    TYPE_PIPELINE: "Pipeline",
    TYPE_DATAFLOW: "Execute",
    TYPE_SPARK_JOB: "sparkjob",
    TYPE_COPY_JOB: "Execute",
}

_JOB_TYPES_FOLDED = {name.casefold(): job for name, job in JOB_TYPES.items()}


def job_type(item_type: Any) -> str | None:
    """The schedule job type of an item type, or `None` for no run item."""
    return _JOB_TYPES_FOLDED.get(normalize_name(item_type).casefold())


def is_run_item(item_type: Any) -> bool:
    """Whether a type is one of the five that have a job history."""
    return job_type(item_type) is not None


#: The type of an item as one plain word: the `type` column of a print (the
#: lock of #140). An item that is no run item is on a board as a model.
MODEL_WORD = "model"
TYPE_WORDS: dict[str, str] = {
    TYPE_NOTEBOOK: "notebook",
    TYPE_PIPELINE: "pipeline",
    TYPE_DATAFLOW: "dataflow",
    TYPE_SPARK_JOB: "spark job",
    TYPE_COPY_JOB: "copy job",
}

_TYPE_WORDS_FOLDED = {name.casefold(): word for name, word in TYPE_WORDS.items()}


def type_word(item_type: Any) -> str:
    """The word for an item type: `model`, or the word of a run item."""
    return _TYPE_WORDS_FOLDED.get(normalize_name(item_type).casefold(), MODEL_WORD)


#: The Fabric type of a model, folded.
_MODEL_FOLDED = "semanticmodel"

#: Where a Fabric type name splits into words: `PaginatedReport`, `SQLEndpoint`.
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def display_word(item_type: Any) -> str:
    """The word a print shows for any item type (#87): the words of the lock
    of #140 for a model and the five run items, and any other type in lower
    case words (`Report` → `report`, `PaginatedReport` → `paginated report`).
    `--json` keeps the tenant's type: this is for a person."""
    name = normalize_name(item_type)
    folded = name.casefold()
    if folded == _MODEL_FOLDED:
        return MODEL_WORD
    if folded in _TYPE_WORDS_FOLDED:
        return _TYPE_WORDS_FOLDED[folded]
    return _WORD_BREAK.sub(" ", name).lower()


# -- job instances ------------------------------------------------------

#: Job status → normalized state. A word that is not here is `unknown`.
_STATUS_MAP = {
    "completed": STATE_OK,
    "failed": STATE_FAILED,
    "cancelled": STATE_FAILED,
    "canceled": STATE_FAILED,
    "inprogress": STATE_RUNNING,
    "notstarted": STATE_RUNNING,
}

#: A job the tenant did not start, because the same job was running. It is not
#: a run, so it is not in the history.
_NOT_A_RUN = "deduped"

#: Job types that are no run of the item. A Dataflow Gen2 files a save or a
#: publish as an `ApplyChanges` job: a good save after a failed run is not a
#: good run.
_NOT_A_RUN_JOB = frozenset({"applychanges"})


def normalize_job_status(status: Any) -> str:
    """A job status as one of the normalized states. Never `ok` for a guess."""
    return _STATUS_MAP.get(str(status or "").strip().casefold(), STATE_UNKNOWN)


def _failure(reason: Any) -> str:
    """`failureReason` as text. An object is kept whole, as JSON."""
    if reason is None or reason == "":
        return ""
    if isinstance(reason, Mapping):
        return json.dumps(reason, ensure_ascii=False, sort_keys=True)
    return str(reason)


#: The state of a job the tenant deduped, kept only for a write (`deduped`).
STATE_DEDUPED = "deduped"


def parse_job_instances(
    rows: Iterable[Mapping[str, Any]], *, deduped: bool = False
) -> tuple[RefreshRun, ...]:
    """Job-instance rows as runs, newest first.

    `invokeType` goes where a refresh keeps its `refreshType`: both say what
    started the run. The order is set here, not trusted from the tenant.

    A deduped job is no run, and a history leaves it out. The verify of
    `fs run` asks for it with `deduped=True`: its row then has the state
    `STATE_DEDUPED`, so the verify can say the tenant did not start the job.
    """
    parsed = []
    for row in rows:
        status = str(row.get("status") or "")
        if status.strip().casefold() == _NOT_A_RUN:
            if deduped:
                parsed.append(
                    RefreshRun(
                        id=str(row.get("id") or ""),
                        state=STATE_DEDUPED,
                        status=status,
                        start_utc=_moment(
                            row.get("startTimeUtc") or row.get("startTime")
                        ),
                    )
                )
            continue
        if str(row.get("jobType") or "").strip().casefold() in _NOT_A_RUN_JOB:
            continue
        run_id = str(row.get("id") or "")
        start = _moment(row.get("startTimeUtc") or row.get("startTime"))
        state = normalize_job_status(status)
        # A success with no id or no start time cannot be placed in the
        # history, so it is not taken as one.
        if state == STATE_OK and (not run_id or start is None):
            state = STATE_UNKNOWN
        parsed.append(
            RefreshRun(
                id=run_id,
                state=state,
                status=status,
                refresh_type=str(row.get("invokeType") or ""),
                start_utc=start,
                end_utc=_moment(row.get("endTimeUtc") or row.get("endTime")),
                error=_failure(row.get("failureReason")),
            )
        )
    return newest_first(parsed)


def summarize_runs(runs: Sequence[RefreshRun]) -> RefreshHealth:
    """The job history of one run item. No run at all is the state `no_runs`."""
    return summarize(runs, empty_state=STATE_NO_RUNS)


def describe_failure(error: Any) -> str:
    """One line out of a stored `failureReason`: its message, else its code."""
    raw = str(error or "").strip()
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    if isinstance(parsed, Mapping):
        message = parsed.get("message")
        if isinstance(message, str) and message.strip():
            return describe_error(message)
    return describe_error(raw)


# -- job schedules ------------------------------------------------------


def schedule_enabled(rows: Iterable[Mapping[str, Any]]) -> bool:
    """Whether at least one schedule of the item is on.

    On is the boolean `true` only. A string such as `"false"`, or any other
    type, is not on: a wrong guess here makes a time out of nothing.
    """
    return any(row.get("enabled") is True for row in rows)


def _bound(value: Any, zone: tzinfo) -> datetime | None:
    """The start or the end of a schedule, shown in the zone of the schedule.

    One with no offset is UTC, as the API documents it. Only the clock times
    of a daily or weekly schedule are in the local zone.
    """
    moment = _moment(value)
    return moment.astimezone(zone) if moment is not None else None


def _every(interval: Any, start: datetime | None, now: datetime) -> datetime | None:
    """The next slot of a schedule that runs every `interval` minutes."""
    if start is None or isinstance(interval, bool):
        return None
    try:
        minutes = int(interval)
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    if start > now:
        return start
    step = timedelta(minutes=minutes)
    first = start.astimezone(UTC)
    passed = (now.astimezone(UTC) - first) // step
    return (first + step * (passed + 1)).astimezone(start.tzinfo)


def _slot(
    days: set[int],
    times: Sequence[Any],
    zone: tzinfo,
    start: datetime | None,
    now: datetime,
) -> datetime | None:
    """The next slot of a schedule that runs on days at clock times."""
    if not days or not times:
        return None
    local = (max(now, start) if start else now).astimezone(zone)
    for offset in range(_SEARCH_DAYS):
        day = (local + timedelta(days=offset)).date()
        if day.weekday() not in days:
            continue
        for slot in times:
            candidate = datetime.combine(day, slot, tzinfo=zone)
            if candidate > now and (start is None or candidate >= start):
                return candidate
    return None


def _zone(zone_id: Any) -> tzinfo | None:
    """The zone of a schedule, or `None` for an id this version cannot map.

    Not `core.refresh.schedule_zone`: that one falls back to UTC, and a slot
    worked out in the wrong zone is a wrong time.
    """
    name = str(zone_id or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(WINDOWS_ZONES.get(name.casefold(), name))
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _next(row: Mapping[str, Any], now: datetime) -> datetime | None:
    config = row.get("configuration")
    if not isinstance(config, Mapping):
        return None
    zone = _zone(config.get("localTimeZoneId"))
    if zone is None:
        return None
    start = _bound(config.get("startDateTime"), zone)
    end = _bound(config.get("endDateTime"), zone)
    kind = str(config.get("type") or "").strip().casefold()
    if kind == "cron":
        candidate = _every(config.get("interval"), start, now)
    elif kind == "daily":
        times = _slot_times(config.get("times"))
        candidate = _slot(set(range(7)), times, zone, start, now)
    elif kind == "weekly":
        days = _slot_days(config.get("weekdays"))
        candidate = _slot(days, _slot_times(config.get("times")), zone, start, now)
    else:
        return None
    if candidate is None or (end is not None and candidate > end):
        return None
    return candidate


def next_run(rows: Iterable[Mapping[str, Any]], *, now: datetime) -> datetime | None:
    """When the item is next due to run: the soonest slot of its schedules.

    `None` when nothing can be stated: no schedule that is on, a kind of
    schedule this version does not know, or a schedule that has ended. No time
    is made up.
    """
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    slots = [
        slot
        for row in rows
        if row.get("enabled") is True and (slot := _next(row, moment)) is not None
    ]
    return min(slots) if slots else None
