"""The activity log — one table, every row a workspace change (ADR 0001 §6).

This module is the whole journal API: the `Event` record, the write paths, the
query, and the portable export. The CLI renders what it returns; the sweep
layer (`core.sweep`) feeds it inferred rows.

Two write paths, because they have different truth and different repeat
behaviour:

- `record()` — an event **this tool performed**. `source` is `fs`, the
  timestamp is exact, the actor is known. A duplicate is a bug, so it raises.
- `ingest_external()` — events **reconstructed** from tenant metadata. `source`
  is `external` and the write is idempotent: a sweep re-reads the same
  `modifiedDate` every time it runs, and re-running a sweep must not multiply
  rows.

**No credential material is ever written here** (ADR §14). Every field of a row
— `detail` and every string beside it — is scanned before the write, and a
secret-shaped key or value is refused outright rather than redacted: a journal
that quietly stores a redacted token is still a journal that was handed one.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fabricsensei.core.state import SOURCE_VALUES, state

SOURCE_FS = "fs"
SOURCE_EXTERNAL = "external"

# Event classes (ADR §6). Storage holds these and nothing else: an unrecognised
# action is a data error, not an "other" bucket.
ACTION_PUBLISH = "publish"
ACTION_REFRESH = "refresh"
ACTION_SCHEDULE = "schedule"
ACTION_PERMISSION = "permission"
ACTION_VIEWS = "views"

ACTIONS = (
    ACTION_PUBLISH,
    ACTION_REFRESH,
    ACTION_SCHEDULE,
    ACTION_PERMISSION,
    ACTION_VIEWS,
)

#: The stored timestamp format. **Microsecond** precision, UTC, fixed width so
#: the column still sorts as text — the query orders on it as a string. The
#: precision is part of the natural key: two legitimate actions on the same
#: item inside one second are two events, not a duplicate.
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

#: How a stored timestamp is *shown* to a person, and the format the journal
#: stored before precision mattered. Reads accept both.
DISPLAY_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

EXPORT_SCHEMA_VERSION = 1

# A `detail` payload is operator-supplied structure, and every string on an
# `Event` can arrive from a tenant. These are the shapes a credential takes, by
# key name and by value.
#
# Keys are NFKC-normalised before matching, so a fullwidth or otherwise
# decorated `ｐａｓｓｗｏｒｄ` is read as the password field it is.
_SECRET_KEY_RE = re.compile(
    r"token|secret|password|passwd|pwd|credential|authorization|bearer"
    r"|api[_\- ]?key|private[_\- ]?key|account[_\- ]?key"
    r"|conn(?:ection)?[_\- ]?str(?:ing)?|connection|dsn",
    re.IGNORECASE,
)

#: The character class a base64/token run is made of, used by the mixed-class
#: rule below.
_RUN = r"[A-Za-z0-9+/=_-]"

# Value shapes. Every one of these is a **substring** test: a credential does
# not have to start the string to be in it. `Server=…;Password=x` under a key
# named `dsn` is the case an anchored rule waves through.
_SECRET_VALUE_RES = (
    # `Authorization: Bearer …`, anywhere in the string.
    re.compile(r"bearer\s+\S", re.IGNORECASE),
    # A JWT — the `eyJ` header, wherever it appears.
    re.compile(r"eyJ[A-Za-z0-9_-]{16,}"),
    # Connection-string and query-string credential assignments.
    re.compile(r"(?:password|passwd|pwd)\s*=", re.IGNORECASE),
    re.compile(r"secret\s*=", re.IGNORECASE),
    re.compile(r"client[_\- ]?secret", re.IGNORECASE),
    re.compile(r"account[_\- ]?key\s*=", re.IGNORECASE),
    # A shared access signature carries its secret in `sig=`.
    re.compile(r"(?<![A-Za-z0-9])sig\s*=", re.IGNORECASE),
    # GitHub personal access tokens, old and new shapes.
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    # A long hex run — an API key or a digest, never a field an operator types.
    re.compile(r"(?<![0-9A-Fa-f])[0-9a-fA-F]{40,}(?![0-9A-Fa-f])"),
    # A long base64-ish run that mixes cases and digits. Ids and names in this
    # tool are hyphenated GUIDs or words, so nothing legitimate is 40+
    # characters of mixed-class token alphabet.
    re.compile(
        f"(?<!{_RUN})"
        f"(?={_RUN}*[a-z])(?={_RUN}*[A-Z])(?={_RUN}*[0-9])"
        f"{_RUN}{{40,}}"
    ),
)


class ActivityError(ValueError):
    """An event is invalid, unsafe to store, or duplicates an existing row."""


def _normalise(value: Any) -> str:
    """NFKC, so a homoglyph or fullwidth spelling matches the plain one."""
    return unicodedata.normalize("NFKC", str(value))


def _secret_key(key: Any) -> bool:
    return bool(_SECRET_KEY_RE.search(_normalise(key)))


def _secret_value(value: str) -> bool:
    text = _normalise(value)
    return any(pattern.search(text) for pattern in _SECRET_VALUE_RES)


def _reject_secrets(value: Any, trail: str = "detail") -> None:
    """Refuse a payload that carries credential material.

    Recursive, because the interesting case is a token nested three levels down
    in a verify result, not one at the top level. A hit is **refused, never
    redacted**: a journal that quietly stores a redacted token is still a
    journal that was handed one.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if _secret_key(key):
                raise ActivityError(
                    f"{trail}.{key} looks like credential material; the activity "
                    "log never stores secrets"
                )
            _reject_secrets(item, f"{trail}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_secrets(item, f"{trail}[{index}]")
        return
    if isinstance(value, str) and _secret_value(value):
        raise ActivityError(
            f"{trail} looks like a token; the activity log never stores secrets"
        )


def _as_utc(moment: datetime) -> datetime:
    """A timezone-aware UTC moment. A naive datetime is ambiguous, so refused."""
    if moment.tzinfo is None:
        raise ActivityError("`when` must be timezone-aware")
    return moment.astimezone(UTC)


def _parse_stamp(raw: str) -> datetime:
    """Read a stored timestamp at either precision.

    Rows written before the key carried microseconds are still rows; a journal
    that refused to read its own history would be worse than an imprecise one.
    """
    for pattern in (TIMESTAMP_FORMAT, DISPLAY_TIMESTAMP_FORMAT):
        try:
            return datetime.strptime(raw, pattern).replace(tzinfo=UTC)
        except ValueError:
            continue
    raise ActivityError(f"unreadable timestamp {raw!r} in the activity log")


@dataclass(frozen=True)
class Event:
    """One row of the activity log. Field names are the ADR §6 schema.

    The natural key is `(profile, tenant_id, workspace_id, item_id, action,
    when)` — `model` is display-only, because model names are not unique across
    profiles or workspaces.
    """

    profile: str
    tenant_id: str
    workspace_id: str
    action: str
    source: str = SOURCE_FS
    when: datetime = field(default_factory=lambda: datetime.now(UTC))
    model: str | None = None
    item_id: str = ""
    who: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        for name in ("profile", "tenant_id", "workspace_id"):
            if not str(getattr(self, name) or "").strip():
                raise ActivityError(f"{name} is required: a row is keyed by where")
        if self.action not in ACTIONS:
            raise ActivityError(
                f"unknown action {self.action!r}: expected one of "
                f"{', '.join(ACTIONS)}"
            )
        if self.source not in SOURCE_VALUES:
            raise ActivityError(
                f"unknown source {self.source!r}: storage holds exactly "
                f"{' or '.join(SOURCE_VALUES)}"
            )
        if not isinstance(self.detail, dict):
            raise ActivityError("detail must be a mapping")
        _as_utc(self.when)
        self.scan_secrets()

    def scan_secrets(self) -> None:
        """Refuse the row if any field carries credential material.

        Every string on the row, not just `detail`. A tenant supplies `model`
        and `who`, an operator supplies `profile` and `item_id`, and a
        credential pasted into any of them is a credential in the journal.
        """
        for name in (
            "profile",
            "tenant_id",
            "workspace_id",
            "action",
            "source",
            "model",
            "item_id",
            "who",
        ):
            value = getattr(self, name)
            if isinstance(value, str):
                _reject_secrets(value, name)
        _reject_secrets(self.detail)

    @property
    def inferred(self) -> bool:
        """Whether this row was reconstructed rather than performed by `fs`."""
        return self.source == SOURCE_EXTERNAL

    @property
    def failed(self) -> bool:
        """Whether the event records a failure. Absent detail is not a failure."""
        result = self.detail.get("result") or self.detail.get("verify")
        return str(result).lower() in {"fail", "failed", "error"} if result else False

    def stamp(self) -> str:
        """The stored, keyed form: microsecond precision."""
        return _as_utc(self.when).strftime(TIMESTAMP_FORMAT)

    def display_stamp(self) -> str:
        """The form a person reads. Second precision, as the ADR renders it."""
        return _as_utc(self.when).strftime(DISPLAY_TIMESTAMP_FORMAT)

    def row(self) -> tuple[Any, ...]:
        return (
            self.stamp(),
            self.profile,
            self.tenant_id,
            self.workspace_id,
            self.model,
            self.item_id or "",
            self.action,
            self.source,
            self.who,
            json.dumps(self.detail, sort_keys=True) if self.detail else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """The `--json` and export contract for one row."""
        return {
            "when": self.stamp(),
            "profile": self.profile,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "model": self.model,
            "item_id": self.item_id or "",
            "action": self.action,
            "source": self.source,
            "inferred": self.inferred,
            "who": self.who,
            "detail": self.detail,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Event:
        raw = row["detail"]
        try:
            detail = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            # A hand-edited database is not a crash: the row still says what
            # happened and when, which is most of its value.
            detail = {"unreadable_detail": True}
        return cls(
            profile=row["profile"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            action=row["action"],
            source=row["source"],
            when=_parse_stamp(row["when"]),
            model=row["model"],
            item_id=row["item_id"] or "",
            who=row["who"],
            detail=detail if isinstance(detail, dict) else {"detail": detail},
        )

    def key(self) -> tuple[str, str, str, str, str, str]:
        """The natural key, as a sweep uses it to skip rows already stored."""
        return (
            self.profile,
            self.tenant_id,
            self.workspace_id,
            self.item_id or "",
            self.action,
            self.stamp(),
        )


_INSERT = (
    'INSERT{conflict} INTO activity ("when", profile, tenant_id, workspace_id,'
    " model, item_id, action, source, who, detail)"
    " VALUES (?,?,?,?,?,?,?,?,?,?)"
)

#: Held for every write of the journal in this process. Blip reads the
#: histories of one workspace side by side, and each read writes its runs: one
#: write at a time, so no writer meets a locked file and drops its rows.
_WRITE = threading.Lock()


def record(event: Event, *, path: Path | None = None) -> Event:
    """Write one `fs`-exact event. Raises on a duplicate — that is a bug."""
    event.validate()
    if event.source != SOURCE_FS:
        raise ActivityError("record() writes fs-exact rows; use ingest_external()")
    with _WRITE, state(path) as connection:
        try:
            connection.execute(_INSERT.format(conflict=""), event.row())
        except sqlite3.IntegrityError as exc:
            raise ActivityError(
                f"an activity row already exists for {event.action} on "
                f"{event.model or event.item_id or event.workspace_id} at "
                f"{event.display_stamp()}"
            ) from exc
        connection.commit()
    return event


def ingest_external(
    events: Iterable[Event], *, path: Path | None = None
) -> tuple[Event, ...]:
    """Write inferred rows idempotently. Returns the rows actually added.

    A sweep re-reads the same `modifiedDate` on every run, so a repeat write is
    the normal case, not an error.
    """
    candidates = list(events)
    for event in candidates:
        event.validate()
        if event.source != SOURCE_EXTERNAL:
            raise ActivityError("ingest_external() writes external rows only")
    added: list[Event] = []
    with _WRITE, state(path) as connection:
        for event in candidates:
            cursor = connection.execute(
                _INSERT.format(conflict=" OR IGNORE"), event.row()
            )
            if cursor.rowcount:
                added.append(event)
        connection.commit()
    return tuple(added)


#: `detail.basis` of a refresh row: the read that made it. The source word on
#: screen stays one of the two locked ones (ADR 0003 §6); the basis is how a
#: reader learns which tenant read the row was inferred from.
BASIS_REFRESH_HISTORY = "refresh history"

#: `detail.basis` of a row made from the job history of a run item. The row
#: has the action `refresh` and the shape of a refresh row: the set of actions
#: is fixed, and a run is the same kind of event. `detail.item_type` holds the
#: type of the item.
BASIS_JOB_HISTORY = "job history"

#: `who` on a scheduled refresh. Refresh history names no user, so a row made
#: from it says `schedule` or says nothing.
WHO_SCHEDULE = "schedule"

#: The `refreshType` the tenant gives a run its schedule started.
_SCHEDULED_TYPE = "scheduled"

#: Run states that are a refresh that ended. A running run has no end yet, and
#: a disabled entry is a run that did not happen.
#:
#: `unknown` is a status word this version does not map, on a run that has an
#: end time. The row is written once and never updated (`INSERT OR IGNORE`),
#: so it keeps `result: unknown` when a later read maps or corrects the status.
_ENDED_RESULTS = {"ok": "ok", "failed": "failed", "unknown": "unknown"}


@dataclass(frozen=True)
class GuardedWrite:
    """What a per-row write did: the rows added, and the rows refused."""

    added: tuple[Event, ...] = ()
    refused: tuple[Event, ...] = ()


def ingest_guarded(
    events: Iterable[Event], *, path: Path | None = None
) -> GuardedWrite:
    """Write inferred rows one guard at a time.

    `ingest_external` checks every row before it writes any, so one row the
    secret guard refuses stops the batch. A tenant read is many rows from many
    items, and one refused name must not cost the rest: the refused rows are
    left out and returned, and the others are written. The guard is the same.
    """
    safe: list[Event] = []
    refused: list[Event] = []
    for event in events:
        try:
            event.validate()
        except ActivityError:
            refused.append(event)
            continue
        safe.append(event)
    added = ingest_external(safe, path=path) if safe else ()
    return GuardedWrite(added=tuple(added), refused=tuple(refused))


def refresh_events(
    runs: Iterable[Any],
    *,
    profile: str,
    tenant_id: str,
    workspace_id: str,
    item_id: str,
    model: str | None = None,
    item_type: str = "",
) -> list[Event]:
    """Refresh-history runs (`core.refresh.RefreshRun`) as `external` rows.

    **Ended runs only.** A row is keyed on its time and the write is
    `INSERT OR IGNORE`, so a run stored while it is in progress stays frozen
    with no result. A run with no end time writes no row; the next read after
    it ends writes it once.

    `when` is the end of the run. `who` is `schedule` for a scheduled run and
    blank for every other type: the history names no user.

    `item_type` names a run item (`core.runs`): the runs are then its job
    history. The rows have the same action, the same key and the same shape.
    Only `detail.basis` and `detail.item_type` differ.
    """
    events: list[Event] = []
    basis = BASIS_JOB_HISTORY if item_type else BASIS_REFRESH_HISTORY
    for run in runs:
        result = _ENDED_RESULTS.get(run.state)
        if result is None or run.end_utc is None:
            continue
        detail: dict[str, Any] = {"basis": basis, "result": result}
        if item_type:
            detail["item_type"] = item_type
        if run.refresh_type:
            detail["refresh_type"] = run.refresh_type
        if run.id:
            detail["request_id"] = run.id
        if run.start_utc is not None:
            detail["started"] = run.start_utc.strftime(DISPLAY_TIMESTAMP_FORMAT)
        if run.duration_seconds is not None:
            detail["duration_s"] = int(run.duration_seconds)
        scheduled = run.refresh_type.strip().casefold() == _SCHEDULED_TYPE
        events.append(
            Event(
                profile=profile,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                action=ACTION_REFRESH,
                source=SOURCE_EXTERNAL,
                when=run.end_utc,
                model=model or None,
                item_id=item_id,
                who=WHO_SCHEDULE if scheduled else None,
                detail=detail,
            )
        )
    return events


def journal_refreshes(
    runs: Iterable[Any],
    *,
    profile: str,
    tenant_id: str,
    workspace_id: str,
    item_id: str,
    model: str | None = None,
    path: Path | None = None,
) -> GuardedWrite:
    """Write the ended runs of one refresh-history read.

    One bad row never costs the others: a run the secret guard refuses is
    left out, and the rest are written.
    """
    return ingest_guarded(
        refresh_events(
            runs,
            profile=profile,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            item_id=item_id,
            model=model,
        ),
        path=path,
    )


def known_keys(
    profile: str | None = None, *, path: Path | None = None
) -> set[tuple[str, ...]]:
    """Natural keys already stored, so a sweep can report what is new."""
    sql = (
        'SELECT profile, tenant_id, workspace_id, item_id, action, "when"'
        " FROM activity"
    )
    params: list[Any] = []
    if profile:
        sql += " WHERE profile = ?"
        params.append(profile)
    with state(path) as connection:
        return {
            (
                row["profile"],
                row["tenant_id"],
                row["workspace_id"],
                row["item_id"] or "",
                row["action"],
                row["when"],
            )
            for row in connection.execute(sql, params)
        }


def query(
    *,
    profile: str | None = None,
    tenant_id: str | None = None,
    model: str | None = None,
    workspace_id: str | None = None,
    action: str | None = None,
    source: str | None = None,
    since: datetime | None = None,
    failed_only: bool = False,
    limit: int | None = 50,
    exclude_basis: str | Sequence[str] | None = None,
    unreadable: list[sqlite3.Row] | None = None,
    path: Path | None = None,
) -> list[Event]:
    """Filtered history, newest first.

    `tenant_id` goes with `profile`: a client name reused for another tenant
    does not show the old tenant's rows.

    `unreadable` is opt-in. With no list, a stored row that can not be parsed
    raises, as before. With a list, that row is left out of the result and
    appended to the list, so one bad row does not cost the caller the rest.

    `model` matches the display name case-insensitively: it is what an operator
    types, and it is never used as a key.

    `exclude_basis` leaves out the rows whose `detail.basis` is that word, or
    one of those words. A
    row with no detail, or a detail that is not JSON, stays in.
    """
    check_filters(action=action, source=source, limit=limit)

    clauses: list[str] = []
    params: list[Any] = []
    if profile:
        clauses.append("profile = ?")
        params.append(profile)
    if tenant_id:
        clauses.append("lower(tenant_id) = lower(?)")
        params.append(tenant_id.strip())
    if model:
        clauses.append("lower(model) = lower(?)")
        params.append(model)
    if workspace_id:
        clauses.append("workspace_id = ?")
        params.append(workspace_id)
    if action:
        clauses.append("action = ?")
        params.append(action)
    if source:
        clauses.append("source = ?")
        params.append(source)
    if since is not None:
        clauses.append('"when" >= ?')
        params.append(_as_utc(since).strftime(TIMESTAMP_FORMAT))
    left_out = (exclude_basis,) if isinstance(exclude_basis, str) else exclude_basis
    for basis in left_out or ():
        clauses.append(
            "CASE WHEN json_valid(detail)"
            " THEN json_extract(detail, '$.basis') END IS NOT ?"
        )
        params.append(basis)

    sql = "SELECT * FROM activity"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += ' ORDER BY "when" DESC, profile, action'
    # `--failed` filters on a JSON field, so it is applied after the rows come
    # back rather than by pushing JSON parsing into SQL. `limit` is applied
    # after it, or a page of successes would hide the failures behind it.
    if limit is not None and not failed_only:
        sql += " LIMIT ?"
        params.append(int(limit))

    with state(path) as connection:
        if unreadable is None:
            events = [Event.from_row(row) for row in connection.execute(sql, params)]
        else:
            events = []
            for row in connection.execute(sql, params):
                try:
                    events.append(Event.from_row(row))
                except ActivityError:
                    unreadable.append(row)
    if failed_only:
        events = [event for event in events if event.failed]
        if limit is not None:
            events = events[: int(limit)]
    return events


def check_filters(
    *, action: str | None = None, source: str | None = None, limit: int | None = 50
) -> None:
    """Refuse a filter value `query` cannot answer. It reads nothing.

    A caller that spends calls before it queries (`fs logs --sweep`) runs this
    first, so a typo costs no call.
    """
    if action is not None and action not in ACTIONS:
        raise ActivityError(
            f"unknown action {action!r}: expected one of {', '.join(ACTIONS)}"
        )
    if source is not None and source not in SOURCE_VALUES:
        raise ActivityError(
            f"unknown source {source!r}: expected {' or '.join(SOURCE_VALUES)}"
        )
    # SQLite reads a negative LIMIT as "no limit", which would turn a typo into
    # the whole table.
    if limit is not None and int(limit) < 1:
        raise ActivityError("--limit takes a positive number of rows")


def since_days(days: float) -> datetime:
    """The cutoff `--since <days>` means."""
    if math.isnan(days) or math.isinf(days):
        raise ActivityError("--since takes a number of days, not nan or inf")
    if days < 0:
        raise ActivityError("--since takes a number of days, not a negative one")
    try:
        return datetime.now(UTC) - timedelta(days=days)
    except OverflowError:
        # More days than a date can hold: `1e12`, or back past the year 1.
        raise ActivityError(
            "--since takes a number of days the calendar can hold"
        ) from None


def export(events: Sequence[Event], destination: Path) -> Path:
    """Write a portable JSON document to a new file. Same secret guard as a write.

    The file is made, never replaced: a path that is there, a symlink too,
    is refused with `ActivityError` and keeps every byte it had.
    """
    for event in events:
        event.scan_secrets()
    document = {
        "schema": EXPORT_SCHEMA_VERSION,
        "exported": datetime.now(UTC).strftime(DISPLAY_TIMESTAMP_FORMAT),
        "events": [event.to_dict() for event in events],
    }
    target = Path(destination).expanduser()
    if target.parent and not target.parent.exists():
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = json.dumps(document, indent=2, sort_keys=True)
    # One exclusive create: no file at the path, or no write. `O_NOFOLLOW` is
    # not needed, `O_EXCL` refuses a symlink at the path.
    try:
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ActivityError(
            f"{target} is there — fs never replaces a file. Name a new path."
        ) from None
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text)
    return target


def parse_scope(scope: str | None) -> tuple[str | None, str | None]:
    """`<client>[/<model>]` (ADR §4). Returns `(client, model)`.

    An empty side is a typo, not a wildcard: `acme/` and `/sales` are refused
    rather than silently widened to the whole estate.
    """
    if not scope:
        return None, None
    client, separator, model = scope.partition("/")
    if separator and not model.strip():
        raise ActivityError(f"invalid scope {scope!r}: expected <client>/<model>")
    if not client.strip():
        raise ActivityError(f"invalid scope {scope!r}: expected <client>[/<model>]")
    return client.strip(), (model.strip() or None)
