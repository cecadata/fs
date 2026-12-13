"""The fleet board — one row per model, across every profile.

Pure logic (ADR §2). The CLI reads the estate and the journal; this module turns
what came back into rows, decides what each row's state is, and answers the
filters. Nothing here opens a socket, and nothing here renders.

**A column with no source is unknown, never healthy.** Every field on a row
carries the difference between "read it, and it is fine" and "could not read
it". A board that paints an unreadable refresh history green is worse than no
board at all, because it is a board an operator would trust (ADR §6).

**A finding is not an error.** Findings — a failed refresh, drift, an anomaly —
are answers, and answers exit `1`. Exit `2` is reserved for a question that
could not be answered at all (ADR §4).

**Journal rows are joined by *where*, not by name.** A model name is display
data and is not unique across profiles or workspaces (ADR §6), so a row is
matched on `(profile, workspace, item id)` first. Only when the journal predates
the ids — a sweep that recorded a name and a workspace but no item id — does the
folded name act as a fallback, and then still inside one workspace.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fabricsensei.core.activity import (
    ACTION_PUBLISH,
    SOURCE_EXTERNAL,
    Event,
)
from fabricsensei.core.inventory import ItemInfo, normalize_name
from fabricsensei.core.refresh import (
    STATE_FAILED,
    STATE_NO_RUNS,
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
)
from fabricsensei.core.runs import is_run_item

#: Row health, worst last. The board's glyph and the exit code both come from
#: this, so there is one ordering of "worse" in the tool.
HEALTH_UNKNOWN = "unknown"
HEALTH_OK = "ok"
HEALTH_WARN = "warn"
HEALTH_FAIL = "fail"

_RANK = {HEALTH_OK: 0, HEALTH_UNKNOWN: 1, HEALTH_WARN: 2, HEALTH_FAIL: 3}

#: How a source read went. `unavailable` is the honest third answer between
#: "read it" and "never asked".
SOURCE_READ = "read"
SOURCE_UNAVAILABLE = "unavailable"
SOURCE_ABSENT = "absent"

#: The window `--changed` means: external activity newer than this many days.
DEFAULT_CHANGED_DAYS = 7

#: How far apart a publish and the `modifiedDate` it produced may be stamped
#: before the difference is read as somebody else's change.
#:
#: A publish and the tenant's record of it are two clocks: we stamp the journal
#: row when the call returns, the tenant stamps `modifiedDate` when it commits.
#: Seconds of disagreement are normal and mean nothing. Without a tolerance,
#: every successful publish reports drift against itself the moment it lands,
#: which trains an operator to ignore the column that matters most.
DRIFT_SKEW_SECONDS = 60


def _folded(value: Any) -> str:
    return normalize_name(value).casefold()


@dataclass(frozen=True)
class JournalView:
    """One model's slice of the activity log.

    `status` says whether the log was consulted and had nothing, or could not be
    consulted at all — the two render differently and must not collapse.
    """

    last_activity: Event | None = None
    last_publish: Event | None = None
    status: str = SOURCE_ABSENT

    @property
    def known(self) -> bool:
        return self.status == SOURCE_READ


def index_events(events: Iterable[Event]) -> dict[tuple[str, str, str], list[Event]]:
    """Journal rows grouped by where they happened.

    Each row is filed under both its id key and its folded-name key inside the
    same workspace, so a lookup can prefer the id and still find rows a sweep
    recorded before ids were known. The name key is scoped to one workspace, so
    two estates' `Sales` models never share a bucket.
    """
    grouped: dict[tuple[str, str, str], list[Event]] = {}
    for event in events:
        # A row that knows its item id is filed under that id and **only** that
        # id. Filing it under the name as well would let a deleted model's
        # history attach itself to the next model published under the same
        # name — a fresh item inheriting someone else's publish record, which
        # is the drift column reporting on an item that no longer exists.
        if event.item_id:
            key = (event.profile, event.workspace_id, f"id:{event.item_id}")
        elif event.model:
            key = (event.profile, event.workspace_id, f"name:{_folded(event.model)}")
        else:
            continue
        grouped.setdefault(key, []).append(event)
    for rows in grouped.values():
        rows.sort(key=lambda row: row.when, reverse=True)
    return grouped


def journal_for(
    index: dict[tuple[str, str, str], list[Event]],
    *,
    profile: str,
    workspace_id: str,
    item_id: str,
    model: str,
    status: str = SOURCE_READ,
) -> JournalView:
    """The journal view for one model. Id key first, folded name as fallback."""
    if status != SOURCE_READ:
        return JournalView(status=status)
    rows = index.get((profile, workspace_id, f"id:{item_id}")) if item_id else None
    if not rows:
        rows = index.get((profile, workspace_id, f"name:{_folded(model)}"))
    if not rows:
        return JournalView(status=SOURCE_READ)
    publishes = [row for row in rows if row.action == ACTION_PUBLISH]
    return JournalView(
        last_activity=rows[0],
        last_publish=publishes[0] if publishes else None,
        status=SOURCE_READ,
    )


def owner_drifted(owner: str | None, expected: str) -> bool | None:
    """Whether an item's owner is not the account that is expected to own it.

    `None` when either half is missing. The one rule for owner drift: the
    board row and the Radar pane both call it.
    """
    if not expected or owner is None:
        return None
    return _folded(owner) != _folded(expected)


@dataclass(frozen=True)
class BoardRow:
    """One model on the board, with every column's provenance attached."""

    profile: str
    workspace: str
    workspace_id: str
    model: str
    item_id: str = ""
    accent: str = ""

    refresh: RefreshHealth | None = None
    refresh_status: str = SOURCE_ABSENT

    owner: str | None = None
    expected_owner: str = ""

    modified_utc: datetime | None = None
    journal: JournalView = field(default_factory=JournalView)

    notes: tuple[str, ...] = ()

    #: The item type, as the tenant spells it. For a run item, `model` holds
    #: its name.
    item_type: str = "SemanticModel"

    #: When a run item is next due, from its schedules (`core.runs.next_run`).
    #: `None` when nothing can be stated, or when the schedules were not read.
    next_run_utc: datetime | None = None

    # -- per-column judgements ------------------------------------------

    @property
    def is_run_item(self) -> bool:
        return is_run_item(self.item_type)

    @property
    def never_ran(self) -> bool:
        """The job history was read and holds no run. An answer, never `ok`."""
        return self.refresh_read and self.refresh.state == STATE_NO_RUNS

    @property
    def refresh_read(self) -> bool:
        """Whether the refresh endpoint answered at all."""
        return self.refresh_status == SOURCE_READ and self.refresh is not None

    @property
    def refresh_known(self) -> bool:
        """Whether that answer says something this board can judge.

        Reading a history is not the same as understanding it. An empty history
        and a status word this version does not map both come back `200 OK`, and
        both must render `⚠ unknown` — a state we cannot name is never a state
        we may paint green.
        """
        return (
            self.refresh_read and self.refresh.answered and not self.never_finished
        )

    @property
    def never_finished(self) -> bool:
        """A run item whose runs are all queued or running: none has ended.

        Its state is `running`, and nothing says yet how a run of it ends, so
        the row is not judged. A model keeps the rule it had.
        """
        if not (self.is_run_item and self.refresh_read):
            return False
        ended = {STATE_OK, STATE_FAILED}
        return self.refresh.state == STATE_RUNNING and not (
            ended & set(self.refresh.states)
        )

    @property
    def refresh_failed(self) -> bool:
        return self.refresh_known and self.refresh.state == STATE_FAILED

    @property
    def anomaly(self) -> bool:
        return self.refresh_known and self.refresh.anomaly

    @property
    def undated_failure(self) -> bool:
        """A failed run the tenant did not time, and so could not be ordered.

        It can never surface as "the latest run", so it surfaces here instead.
        Hiding it would be the board's worst failure mode: an outage sorted out
        of sight by a missing timestamp.
        """
        return self.refresh_read and bool(self.refresh.undated_failures)

    @property
    def last_refresh_utc(self) -> datetime | None:
        return self.refresh.when if self.refresh_known else None

    @property
    def owner_drift(self) -> bool | None:
        """`True`, `False`, or `None` when the tenant did not say who owns it.

        An unread owner is not a drifted owner. Collapsing the two would put a
        finding on every item in an estate whose principal cannot call the
        datasets endpoint.
        """
        return owner_drifted(self.owner, self.expected_owner)

    @property
    def drift(self) -> bool | None:
        """Whether the deployed item moved since `fs` last published it.

        Drift is the journal against the tenant: our last publish row says what
        we put there and when, `modifiedDate` says when it last changed. A later
        modification is someone else's change — the Desktop republish nobody
        told us about. Missing either half is `None`: unknown, not clean.
        """
        published = self.journal.last_publish
        if published is None or self.modified_utc is None:
            return None
        skew = timedelta(seconds=DRIFT_SKEW_SECONDS)
        return self.modified_utc > published.when + skew

    def changed(self, days: float = DEFAULT_CHANGED_DAYS) -> bool:
        """Whether the newest journal row is a *recent* external change.

        The window is the point of the column: every estate has an externally
        published model somewhere in its history, and "changed at some time in
        the past" selects the whole fleet and tells an operator nothing.
        """
        latest = self.journal.last_activity
        if latest is None or latest.source != SOURCE_EXTERNAL:
            return False
        return latest.when >= datetime.now(UTC) - timedelta(days=days)

    @property
    def findings(self) -> tuple[str, ...]:
        """Every finding on this row, in the order a reader should see them."""
        found: list[str] = []
        if self.refresh_failed:
            found.append("refresh_failed")
        if self.undated_failure:
            found.append("undated_failure")
        if self.drift:
            found.append("drift")
        if self.owner_drift:
            found.append("owner_drift")
        if self.anomaly:
            found.append("anomaly")
        return tuple(found)

    @property
    def unknowns(self) -> tuple[str, ...]:
        """Every column on this row whose source did not answer."""
        missing: list[str] = []
        if not self.refresh_known:
            missing.append("refresh")
        if self.drift is None:
            missing.append("drift")
        # A run item has no owner this version reads: nothing was asked.
        if self.owner_drift is None and not self.is_run_item:
            missing.append("owner")
        if not self.journal.known:
            missing.append("activity")
        return tuple(missing)

    @property
    def unread(self) -> tuple[str, ...]:
        """The unknowns that count against the row's health.

        Drift with no publish row is left out. `fs` never published that
        model, so there is no drift to read: the receipt calls the row healthy,
        and `health` must agree with it (#183). `unknowns` still names `drift`
        as the reason the column is empty.
        """
        no_source = self.journal.last_publish is None
        return tuple(
            name for name in self.unknowns if not (name == "drift" and no_source)
        )

    @property
    def health(self) -> str:
        """The row's glyph state. A failure outranks a warning outranks unknown."""
        if self.refresh_failed:
            return HEALTH_FAIL
        if self.findings:
            return HEALTH_WARN
        if self.unread:
            return HEALTH_UNKNOWN
        return HEALTH_OK

    def stale(self, days: float) -> bool:
        """Whether the last refresh is older than `days`. Unknown is not stale."""
        when = self.last_refresh_utc
        if when is None:
            return False
        return when < datetime.now(UTC) - timedelta(days=days)

    def to_dict(self) -> dict[str, Any]:
        """The `--json` contract for one row. Stable keys, no credential data."""
        publish = self.journal.last_publish
        latest = self.journal.last_activity
        return {
            "profile": self.profile,
            "workspace": self.workspace,
            "workspace_id": self.workspace_id,
            "model": self.model,
            "item_id": self.item_id,
            "health": self.health,
            "findings": list(self.findings),
            "unknown": list(self.unknowns),
            "refresh": {
                "status": self.refresh_status,
                **(self.refresh.to_dict() if self.refresh else {}),
            },
            "drift": self.drift,
            "modified_utc": (
                self.modified_utc.isoformat() if self.modified_utc else None
            ),
            "owner": self.owner,
            "expected_owner": self.expected_owner or None,
            "owner_drift": self.owner_drift,
            "last_publish": publish.to_dict() if publish else None,
            "last_activity": latest.to_dict() if latest else None,
            "activity_status": self.journal.status,
            "changed": self.changed(),
            "changed_window_days": DEFAULT_CHANGED_DAYS,
            "notes": list(self.notes),
            # Appended, never inserted: the keys above do not move.
            "type": self.item_type,
            "next_run_utc": (
                self.next_run_utc.astimezone(UTC).isoformat()
                if self.next_run_utc
                else None
            ),
        }


@dataclass(frozen=True)
class Filters:
    """The state filters, exactly as ADR §4 locks them."""

    failed: bool = False
    stale_days: float | None = None
    drift: bool = False
    anomaly: bool = False
    changed: bool = False
    #: The window `--changed` looks back over. A value, not a second flag mode:
    #: ADR §4 lists `--changed` as a bare state flag, so the window is tunable
    #: beside it rather than by giving the flag an argument.
    changed_days: float = DEFAULT_CHANGED_DAYS

    @property
    def any(self) -> bool:
        return bool(
            self.failed
            or self.stale_days is not None
            or self.drift
            or self.anomaly
            or self.changed
        )

    @property
    def named(self) -> tuple[str, ...]:
        """The filters the caller actually typed, for the exit-code rules."""
        asked: list[str] = []
        if self.failed:
            asked.append("failed")
        if self.stale_days is not None:
            asked.append("stale")
        if self.drift:
            asked.append("drift")
        if self.anomaly:
            asked.append("anomaly")
        if self.changed:
            asked.append("changed")
        return tuple(asked)

    def to_dict(self) -> dict[str, Any]:
        return {
            "failed": self.failed,
            "stale_days": self.stale_days,
            "drift": self.drift,
            "anomaly": self.anomaly,
            "changed": self.changed,
            "changed_days": self.changed_days,
        }

    def matches(self, row: BoardRow) -> bool:
        """Whether one row survives the filters.

        Filters are a union, not an intersection: `--failed --drift` asks for
        everything that is either, which is how an operator reads a list of
        things to look at. With no filter every row matches.
        """
        if not self.any:
            return True
        if self.failed and row.refresh_failed:
            return True
        if self.stale_days is not None and row.stale(self.stale_days):
            return True
        if self.drift and row.drift:
            return True
        if self.anomaly and row.anomaly:
            return True
        return bool(self.changed and row.changed(self.changed_days))


#: Which filter each row column depends on, for the "could not answer what you
#: named" rule below.
_FILTER_SOURCE = {
    "failed": "refresh",
    "stale": "refresh",
    "drift": "drift",
    "anomaly": "refresh",
    "changed": "activity",
}


def apply_filters(rows: Sequence[BoardRow], filters: Filters) -> list[BoardRow]:
    return [row for row in rows if filters.matches(row)]


def unanswered_filters(
    rows: Sequence[BoardRow], filters: Filters
) -> tuple[str, ...]:
    """Filters whose source answered for no row at all.

    A filter over a column that is unknown everywhere did not return "nothing
    matched" — it could not be evaluated, which is exit `2` (ADR §6). One row
    with a real answer is enough to make the run answerable.
    """
    if not rows:
        return filters.named
    blind: list[str] = []
    for name in filters.named:
        source = _FILTER_SOURCE[name]
        if all(source in row.unknowns for row in rows):
            blind.append(name)
    return tuple(blind)


def worst_health(rows: Sequence[BoardRow]) -> str:
    """The worst health on the board, or `ok` for an empty board."""
    if not rows:
        return HEALTH_OK
    return max((row.health for row in rows), key=lambda health: _RANK[health])


def counts(rows: Sequence[BoardRow]) -> dict[str, int]:
    """How many rows are in each health state. Every key always present."""
    tally = dict.fromkeys((HEALTH_OK, HEALTH_WARN, HEALTH_FAIL, HEALTH_UNKNOWN), 0)
    for row in rows:
        tally[row.health] += 1
    return tally


def sort_rows(rows: Iterable[BoardRow]) -> list[BoardRow]:
    """Worst first, then alphabetically — the order an operator triages in."""
    return sorted(
        rows,
        key=lambda row: (
            -_RANK[row.health],
            row.profile.casefold(),
            row.workspace.casefold(),
            row.model.casefold(),
        ),
    )


def publishable_models(items: Sequence[ItemInfo]) -> tuple[ItemInfo, ...]:
    """The items a board row is built for: semantic models.

    A board row is about refresh health, and a report has none. Reports still
    reconcile — that is what `fs ws audit` is for — but they would fill a
    refresh board with rows that can only ever read unknown.
    """
    return tuple(item for item in items if _folded(item.type) == "semanticmodel")


def run_items(items: Sequence[ItemInfo]) -> tuple[ItemInfo, ...]:
    """The items that run a job: the five types of `core.runs`."""
    return tuple(item for item in items if is_run_item(item.type))


def scope_argument(row: BoardRow) -> str:
    """`<client>/<model>` as a shell argument, quoted.

    Both halves are externally sourced — a profile name from a hand-edited
    config, a model name from a tenant — and this string is printed for an
    operator to copy into a shell. `shlex.quote` makes it one argument whatever
    it contains; the renderer escapes it again for rich markup on the way out.
    """
    return shlex.quote(f"{row.profile}/{row.model}")


#: Between the command and the prose of the printed bottom line.
NEXT_SEPARATOR = "  —  "


def next_command(
    rows: Sequence[BoardRow], filters: Filters, *, scoped: int | None = None
) -> str:
    """The bottom line as the board prints it: the command of `next_step`,
    then its prose when it has some."""
    command, reason = next_step(rows, filters, scoped=scoped)
    return f"{command}{NEXT_SEPARATOR}{reason}" if reason else command


def next_step(
    rows: Sequence[BoardRow], filters: Filters, *, scoped: int | None = None
) -> tuple[str, str]:
    """The bottom line: what to run next, given what is on screen, as
    (the command, why in prose). The prose is `""` when the command says it.
    `--json` gives the two apart (#87): `next_command` is a command only.

    The board always ends on a command. A row that needs attention names the
    command that explains it; a clean board names the one that keeps it clean.

    `scoped` is how many rows existed *before* the filters ran. It separates
    the two empty boards, which want opposite advice: an estate with no models
    to show, and an estate whose models all failed the filter.
    """
    if not rows:
        if scoped:
            return "fs blip", "nothing matched; drop the filters to see every item"
        if filters.any:
            return "fs blip", "no item to filter; drop the filters to see every item"
        return "fs connect", "no profile has a linked workspace yet"
    # Blip writes the runs of a model to the journal. The runs of a run item
    # get there by a sweep only, so a `fs logs` line names a model only.
    models = [row for row in rows if not row.is_run_item]
    failing = [row for row in models if row.refresh_failed or row.undated_failure]
    if failing:
        return f"fs logs {scope_argument(failing[0])} --failed", ""
    drifted = [row for row in rows if row.drift]
    if drifted:
        return f"fs ws audit --profile {shlex.quote(drifted[0].profile)}", ""
    owner_drift = [row for row in rows if row.owner_drift]
    if owner_drift:
        return f"fs ws audit --profile {shlex.quote(owner_drift[0].profile)}", ""
    slow = [row for row in models if row.anomaly]
    if slow:
        return f"fs logs {scope_argument(slow[0])} --action refresh", ""
    found = [row for row in rows if row.is_run_item and row.findings]
    if found:
        return (
            f"fs --json blip {shlex.quote(found[0].profile)}",
            "a run item has a finding; its row holds the reason",
        )
    unknown = [row for row in rows if row.unread and not row.never_ran]
    if unknown:
        return "fs selftest", f"{len(unknown)} row(s) could not be read in full"
    if filters.any:
        # A match is a finding (exit 1), so the line counts and never says clean.
        return (
            "fs blip",
            f"{len(rows)} item(s) matched; drop the filters to see every item",
        )
    return "fs logs --sweep", "everything is healthy; refresh the log"
