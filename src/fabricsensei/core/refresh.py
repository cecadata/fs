"""Refresh history — what a model's recent runs say about its health.

Pure logic (ADR §2): nothing here opens a socket. `fabric.estate` hands this
module the rows the Power BI refresh-history endpoint returned, and this module
decides what they mean.

**Reading history is not triggering a refresh.** Nothing in this module, and
nothing that calls it, mutates a tenant. Triggering arrives in a later version
behind the writes gate (ADR §7); until then the board reports and does not act.

**`Unknown` means running.** The refresh endpoint spells an in-progress run
`Unknown`, which is the one status a naive mapping gets backwards — it would
report a running refresh as an unreadable one and put a `⚠` on a healthy model.

**`Disabled` is an answer, not an unknown.** A model whose schedule is off is a
state the tenant named, so it is mapped rather than left to fall through to
`unknown`: an unmapped `Disabled` puts `⚠ unknown` on a model nobody has a
problem with, and a board that warns about a deliberate setting is a board an
operator stops reading. It is not a finding and not a warning — it is the
absence of a schedule, and it renders as such.

**An anomaly is a comparison, not a threshold.** No fixed number of minutes is
"slow": a model that takes twelve minutes every night is healthy, and one that
takes ninety seconds after a week of thirty is not. So the flag is the latest
successful duration against the average of the five successes before it, and a
model without that history is *unflagged*, never guessed at.

**A failure reason is quoted, never explained.** `serviceExceptionJson` is kept
as the tenant wrote it and reduced to one line for a pane; nothing here maps a
tenant's error prose to plain English. That corpus is v0.4 work (`fs why`), and
a half-built one that guesses wrong about a refresh failure is worse than the
raw string, which is at least true.

**A schedule is the tenant's, in the tenant's time zone.** `refreshSchedule`
answers with Windows zone ids (`Eastern Standard Time`), so the next run is
computed in that zone and rendered with its abbreviation. A zone this version
cannot map falls back to UTC and *says* `UTC` on screen, which is a visible
approximation rather than a silent one — a next-run time in the wrong zone is
the kind of wrong an operator acts on.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fabricsensei.core.redact import cut_secrets

#: Normalized run states. Stable strings: they reach `--json`.
STATE_OK = "ok"
STATE_FAILED = "failed"
STATE_RUNNING = "running"
#: The schedule is off. A named state, and the only one that is neither a run
#: that happened nor a run that is happening.
STATE_DISABLED = "disabled"
STATE_UNKNOWN = "unknown"
#: The history of a run item was read and holds no run (`core.runs`). An answer,
#: and never `ok`: an item that never ran did not run well.
STATE_NO_RUNS = "no_runs"

#: Tenant status → normalized state. `Unknown` is the endpoint's spelling of
#: "in progress", not of "we could not tell"; `Disabled` is its spelling of "no
#: schedule", which is an answer and not a degraded read.
_STATUS_MAP = {
    "completed": STATE_OK,
    "succeeded": STATE_OK,
    "success": STATE_OK,
    "failed": STATE_FAILED,
    "cancelled": STATE_FAILED,
    "canceled": STATE_FAILED,
    "unknown": STATE_RUNNING,
    "inprogress": STATE_RUNNING,
    "notstarted": STATE_RUNNING,
    "disabled": STATE_DISABLED,
}

#: How many prior successful runs the anomaly average is taken over.
TRAILING_WINDOW = 5

#: The fewest runs an average may be taken over. Two samples are a coincidence:
#: a model's second-ever refresh would be "twice the average" on any ordinary
#: variation, and a board that cries anomaly at every new model is a board an
#: operator learns to ignore.
MIN_BASELINE_RUNS = 3

#: How much longer than that average counts as an anomaly.
ANOMALY_FACTOR = 2.0


def _moment(value: Any) -> datetime | None:
    """An ISO timestamp out of a tenant row, or `None` when it is not one."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class RefreshRun:
    """One refresh run, as the tenant recorded it."""

    id: str
    state: str
    status: str = ""
    refresh_type: str = ""
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    #: `serviceExceptionJson`, exactly as the tenant wrote it. Raw on purpose:
    #: it is the only record of *why* a refresh failed, and a parse that throws
    #: away the parts it did not recognise throws away the one line an operator
    #: would have searched for. `describe_error` reduces it for a pane.
    error: str = ""

    @property
    def duration_seconds(self) -> float | None:
        """How long the run took, or `None` when it cannot be computed.

        A run still going has no duration, and a negative span means the tenant
        stamped the two ends inconsistently — neither is a number to average.
        """
        if self.start_utc is None or self.end_utc is None:
            return None
        seconds = (self.end_utc - self.start_utc).total_seconds()
        return seconds if seconds >= 0 else None

    @property
    def succeeded(self) -> bool:
        return self.state == STATE_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "status": self.status,
            "refresh_type": self.refresh_type,
            "start_utc": self.start_utc.isoformat() if self.start_utc else None,
            "end_utc": self.end_utc.isoformat() if self.end_utc else None,
            "duration_seconds": self.duration_seconds,
            # Appended, never inserted: a consumer that reads this contract
            # positionally does not exist, but one that diffs it does.
            # The secret is cut; hosts and URLs stay (`AGENTS.md`).
            "error": cut_secrets(self.error),
        }


#: Keys a `serviceExceptionJson` blob puts the readable half of a failure in,
#: in the order they are worth showing. `errorDescription` is the sentence; the
#: code is what is left when the tenant sent no sentence.
_ERROR_KEYS = ("errorDescription", "errorCode", "error", "message", "code")

#: How much of a failure reason a pane line carries. The pane is one column of
#: a terminal, and a stack trace pasted into it pushes the pinned rows out of
#: sight — which is the one thing a fixed pane may not do (ADR 0003 §2).
MAX_ERROR_CHARS = 160


def _readable(parsed: Any, *, depth: int = 0) -> str:
    """The first readable string under the known keys, two nested levels deep.

    A value that is itself a JSON object in a string — the tenant sends
    `errorDescription` that way for gateway and token failures — is decoded and
    searched the same way.
    """
    if not isinstance(parsed, Mapping) or depth > 2:
        return ""
    for key in _ERROR_KEYS:
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            try:
                inner = json.loads(value)
            except ValueError:
                return value.strip()
            return _readable(inner, depth=depth + 1) or value.strip()
        nested = _readable(value, depth=depth + 1)
        if nested:
            return nested
    return ""


def describe_error(error: Any) -> str:
    """One line out of a `serviceExceptionJson` blob.

    The blob is usually JSON and occasionally is not, so the parse is tried and
    the raw string is the fallback rather than the error case. Nothing is
    translated: this is the tenant's own words, collapsed to one line and
    capped, until the `fs why` corpus lands in v0.5.

    The tenant nests some blobs — `{"error": {"code": ...}}`, or a JSON string
    inside `errorDescription` — so those are searched the same way (`_readable`).
    """
    raw = str(error or "").strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    text = _readable(parsed) or raw
    collapsed = " ".join(text.split())
    if len(collapsed) <= MAX_ERROR_CHARS:
        return collapsed
    return f"{collapsed[:MAX_ERROR_CHARS]}…"


def normalize_status(status: Any) -> str:
    """A tenant refresh status as one of the five normalized states."""
    return _STATUS_MAP.get(str(status or "").strip().casefold(), STATE_UNKNOWN)


def parse_refresh_history(rows: Iterable[Mapping[str, Any]]) -> tuple[RefreshRun, ...]:
    """Recorded or live refresh rows as `RefreshRun`, newest first.

    The endpoint already answers newest first, but the order is re-established
    here rather than trusted: every downstream question — the latest run, the
    trailing average, the sparkline — is an ordering question, and a board that
    reports last week's failure as tonight's is worse than no board.
    """
    parsed = [
        RefreshRun(
            id=str(row.get("requestId") or row.get("id") or ""),
            state=normalize_status(row.get("status")),
            status=str(row.get("status") or ""),
            refresh_type=str(row.get("refreshType") or ""),
            start_utc=_moment(row.get("startTime")),
            end_utc=_moment(row.get("endTime")),
            error=str(row.get("serviceExceptionJson") or ""),
        )
        for row in rows
    ]
    return newest_first(parsed)


def newest_first(runs: Iterable[RefreshRun]) -> tuple[RefreshRun, ...]:
    """Runs ordered by start time, newest first.

    A row with no start time sorts last rather than being dropped: it is still
    a run that happened, and its state still counts.
    """
    return tuple(
        sorted(
            runs,
            key=lambda run: (
                run.start_utc is not None,
                run.start_utc or datetime.min.replace(tzinfo=UTC),
            ),
            reverse=True,
        )
    )


def trailing_average(
    runs: Sequence[RefreshRun], *, window: int = TRAILING_WINDOW
) -> float | None:
    """Mean duration of the `window` successful runs *before* the latest one.

    Three exclusions, each of which would otherwise manufacture an anomaly:

    - **The latest run.** It is the value being judged, and including it in its
      own baseline drags the average toward it and hides the outlier.
    - **Failures.** A refresh that died after ten seconds is not a fast one.
    - **Zero-length runs.** A start and end stamped identically is a tenant
      artefact, not a refresh that took no time, and one of them halves the
      average it lands in.

    Fewer than `MIN_BASELINE_RUNS` survivors returns `None`: no baseline, and a
    model with no baseline is never flagged.
    """
    durations = [
        run.duration_seconds
        for run in runs[1:]
        if run.succeeded
        and run.duration_seconds is not None
        and run.duration_seconds > 0
    ]
    sample = durations[:window]
    if len(sample) < MIN_BASELINE_RUNS:
        return None
    return sum(sample) / len(sample)


@dataclass(frozen=True)
class RefreshHealth:
    """What a model's refresh history says, ready to render.

    `average` is `None` when there is no baseline, and `anomaly` is then `False`
    rather than unknown: an unmeasurable run is not a slow one.
    """

    latest: RefreshRun | None = None
    average_seconds: float | None = None
    anomaly: bool = False
    durations: tuple[float, ...] = ()
    #: Every run's state, oldest first — the same direction as `durations`,
    #: because both are read left to right as a series. Unlike `durations` this
    #: one keeps the failures, so a reader of the JSON sees every outage, not
    #: only the runs that finished.
    states: tuple[str, ...] = ()
    runs: int = 0
    #: Failed runs the tenant returned with no usable start time. They cannot be
    #: ordered, so they can never be "the latest run" — and a failure that
    #: cannot be ordered must still be visible rather than sorted out of sight.
    undated_failures: int = 0
    #: What `state` says when the history holds no run. A model says `unknown`.
    #: A run item says `no_runs` (`core.runs.summarize_runs`).
    empty_state: str = STATE_UNKNOWN

    @property
    def state(self) -> str:
        return self.latest.state if self.latest else self.empty_state

    @property
    def answered(self) -> bool:
        """Whether this history says anything a board can judge.

        Three ways it does not, and all three must read `⚠ unknown` rather than
        green: no runs at all, a latest run the tenant timed out of, and a
        status word this version does not recognise. A refresh state we cannot
        map is **not** a healthy refresh — an unrecognised word is exactly when
        a board must not guess.

        `disabled` is on the other side of that line. It is a word this version
        does recognise, so the board can judge it: the schedule is off, which
        is answered and unremarkable, never an unknown.
        """
        return self.latest is not None and self.state != STATE_UNKNOWN

    @property
    def when(self) -> datetime | None:
        """When the latest run finished, or started if it is still going."""
        if self.latest is None:
            return None
        return self.latest.end_utc or self.latest.start_utc

    @property
    def duration_seconds(self) -> float | None:
        return self.latest.duration_seconds if self.latest else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "answered": self.answered,
            "when_utc": self.when.isoformat() if self.when else None,
            "duration_seconds": self.duration_seconds,
            "trailing_average_seconds": self.average_seconds,
            "trailing_window": TRAILING_WINDOW,
            "anomaly": self.anomaly,
            "runs": self.runs,
            "undated_failures": self.undated_failures,
            "durations": list(self.durations),
            "latest": self.latest.to_dict() if self.latest else None,
            # Appended for the same reason `RefreshRun.error` is: the shape a
            # consumer already pinned on does not move.
            "states": list(self.states),
        }


def summarize(
    runs: Sequence[RefreshRun], *, empty_state: str = STATE_UNKNOWN
) -> RefreshHealth:
    """One model's refresh history, reduced to what the board renders.

    `durations` is oldest-first because that is the direction a sparkline is
    read in, and it holds successful runs only — a failure that stopped after
    ten seconds is not a fast refresh, and plotting it as one would draw a
    reassuring trend out of an outage.

    `empty_state` is the state of a history with no run.
    """
    if not runs:
        return RefreshHealth(empty_state=empty_state)
    latest = runs[0]
    average = trailing_average(runs)
    duration = latest.duration_seconds
    anomaly = (
        latest.succeeded
        and duration is not None
        and average is not None
        and average > 0
        and duration > average * ANOMALY_FACTOR
    )
    durations = [
        run.duration_seconds
        for run in reversed(runs)
        if run.succeeded and run.duration_seconds is not None
    ]
    return RefreshHealth(
        latest=latest,
        average_seconds=average,
        anomaly=anomaly,
        durations=tuple(durations),
        states=tuple(run.state for run in reversed(runs)),
        runs=len(runs),
        undated_failures=sum(
            1
            for run in runs
            if run.start_utc is None and run.state == STATE_FAILED
        ),
    )


# -- the schedule -------------------------------------------------------

#: Windows time-zone id → IANA. `refreshSchedule` answers with Windows ids, and
#: `zoneinfo` speaks IANA, so the two have to be bridged somewhere. A short,
#: named table rather than a dependency on the full CLDR mapping: these are the
#: zones the estates this tool is pointed at actually sit in, and a table
#: somebody can read is a table somebody can correct.
WINDOWS_ZONES = {
    "utc": "UTC",
    "eastern standard time": "America/New_York",
    "central standard time": "America/Chicago",
    "mountain standard time": "America/Denver",
    "us mountain standard time": "America/Phoenix",
    "pacific standard time": "America/Los_Angeles",
    "alaskan standard time": "America/Anchorage",
    "hawaiian standard time": "Pacific/Honolulu",
    "atlantic standard time": "America/Halifax",
    "gmt standard time": "Europe/London",
    "greenwich standard time": "Atlantic/Reykjavik",
    "w. europe standard time": "Europe/Berlin",
    "central europe standard time": "Europe/Budapest",
    "central european standard time": "Europe/Warsaw",
    "romance standard time": "Europe/Paris",
    "e. europe standard time": "Europe/Chisinau",
    "fle standard time": "Europe/Kyiv",
    "gtb standard time": "Europe/Athens",
    "russian standard time": "Europe/Moscow",
}

#: Where an unmappable zone lands. UTC and not the operator's own local zone:
#: a next-run time silently re-based onto the *reader's* clock is wrong in a way
#: nothing on screen would show, while `UTC` beside the time says what happened.
FALLBACK_ZONE = "UTC"

#: `date.weekday()` for each day name the endpoint uses.
_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

#: How far ahead a next-run search looks. Eight days, not seven: a schedule
#: whose only day is today and whose only time has already passed has its next
#: run a week from today, and a seven-day window ends one day short of it.
_SEARCH_DAYS = 8


def schedule_zone(zone_id: Any) -> tzinfo:
    """The tenant's refresh zone as something `datetime` can use.

    Three steps, in order: the Windows table, then the id itself in case a
    tenant answered with an IANA name, then UTC. Never an exception — a zone
    this version has not met is a reason to say `UTC` on screen, not a reason
    for a detail pane to fail to draw.
    """
    name = str(zone_id or "").strip()
    mapped = WINDOWS_ZONES.get(name.casefold(), name)
    for candidate in (mapped, FALLBACK_ZONE):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    # No tz database on this machine at all. `UTC` is still a real zone.
    return UTC


def _slot_times(values: Any) -> list[time]:
    """The `HH:MM` strings of a schedule, sorted, with the unparseable dropped.

    A time the endpoint spells in a way this version cannot read is skipped
    rather than guessed at: the remaining slots still produce a next run, and a
    made-up minute would be printed with the same confidence as a real one.
    """
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return []
    slots = []
    for value in values:
        text = str(value or "").strip()
        try:
            slots.append(time.fromisoformat(text))
        except ValueError:
            continue
    return sorted(slots)


def _slot_days(values: Any) -> set[int]:
    """The weekday numbers of a schedule, as `date.weekday()` counts them."""
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return set()
    return {
        _WEEKDAYS[key]
        for value in values
        if (key := str(value or "").strip().casefold()) in _WEEKDAYS
    }


def next_scheduled(
    schedule_rows: Sequence[Mapping[str, Any]], *, now: datetime
) -> datetime | None:
    """When this model is next due to refresh, in the tenant's own zone.

    `None` for every case where nothing can be *stated*: no schedule row, a
    schedule that is switched off, no days, no times, or no slot inside the
    search window. The caller decides which of those reads `○ schedule off` and
    which reads `⚠ unknown` — this function does not invent a time, and an
    invented next-run time is one an operator plans around.

    The answer is aware and in the schedule's zone, not in UTC and not in the
    reader's, so `%Z` renders the abbreviation the tenant's own portal shows.
    """
    row = next(iter(schedule_rows), None)
    if row is None or not row.get("enabled", False):
        return None
    days = _slot_days(row.get("days"))
    times = _slot_times(row.get("times"))
    if not days or not times:
        return None
    zone = schedule_zone(row.get("localTimeZoneId"))
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    local = moment.astimezone(zone)
    for offset in range(_SEARCH_DAYS):
        day = (local + timedelta(days=offset)).date()
        if day.weekday() not in days:
            continue
        for slot in times:
            candidate = datetime.combine(day, slot, tzinfo=zone)
            if candidate > moment:
                return candidate
    return None
