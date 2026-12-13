"""Sync a lakehouse SQL endpoint with its tables (#148).

A lakehouse SQL endpoint reads its own copy of the table metadata. When the
copy lags, reports read stale data until a sync. This write starts that sync
("Refresh Sql Endpoint Metadata", a long-running operation) and waits for it.

- `plan` reads the lakehouse list of the workspace and the lakehouse itself
  (GET only), for the id of its SQL endpoint. The tenant gives no last sync
  time before the sync, so the plan says `unknown` before.
- The one request is a POST to the endpoint's `refreshMetadata`, with no body:
  every table, the tenant's own timeout.
- `verify` reads the table results from the body of a `200`, or waits on the
  operation of a `202` with the gate's bounded `poll` and reads its result.
  The postcondition is an operation that reached `Succeeded` and no table
  that failed. Each failed table is one unmet line, in redacted text.
- Budget: the reads spend the client's call budget (the reader does). The
  plan refuses when the budget has less than `NEEDED` calls above its
  reserve, and the wait stops with an unmet `budget` line when it runs out.
- A list of lakehouses with a next page is refused: `fs` reads one page.

`lakehouse_to_sync` is for the Radar row `Refresh SQL endpoint` (#146): the
lakehouse a Direct Lake model reads. No read of v0.4 gives a model's source
yet, so it works over `ModelSource`, the shape such a read will fill.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar
from urllib.parse import urlsplit

from fabricsensei.core import budget, gate
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes import seg

OPERATION = "lakehouse.sql-sync"

#: The value before the sync: the tenant names no last sync time.
UNKNOWN = "unknown"
#: The value after the sync.
AFTER = "the SQL endpoint reads the lakehouse tables again"

#: Why a plan is refused, as `unanswered` names it.
REFUSED_LAKEHOUSE = "lakehouse"

#: The provisioning status of a SQL endpoint that can take a sync.
ENDPOINT_READY = "Success"

#: The states of a long-running operation. Any other state has ended.
OPERATION_SUCCEEDED = "Succeeded"
OPERATION_WAITING = frozenset({"NotStarted", "Running"})

#: The table status of a failed table sync.
TABLE_FAILED = "Failure"

#: The wait: 100 reads, 10 s apart, a little longer than the tenant's own
#: timeout of 15 minutes. `gate.poll` caps both. A read that the tenant
#: throttled waits its `Retry-After` instead, up to `gate.POLL_MAX_INTERVAL`.
POLL_ATTEMPTS = 100
POLL_INTERVAL = 10.0

#: The calls a sync needs above the budget's reserve before it sends: the
#: two reads of the plan made again, the one read of the result, and a
#: reserve of poll reads (two minutes at 10 s).
REFUSED_BUDGET = "budget"
PLAN_READS = 2
RESULT_READS = 1
POLL_RESERVE = 12
NEEDED = PLAN_READS + RESULT_READS + POLL_RESERVE

#: An operation id is a UUID, nothing else.
_OPERATION_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

#: What the poll's probe gives back when the budget ran out during the wait.
_BUDGET_SPENT: Mapping[str, Any] = {"status": REFUSED_BUDGET}


def _wait(seconds: float) -> None:
    time.sleep(seconds)


def _clean(value: Any) -> str:
    """Text from the tenant, as it may reach stderr, `--json` or the
    journal: every secret, URL, email and host cut (`core.redact`)."""
    return redact_text(str(value))


def _at(value: Any, *keys: str) -> Any:
    """`value[k1][k2]...`, or `None` where a level is no mapping."""
    for key in keys:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value


def lakehouses_path(workspace_id: str) -> str:
    return f"/workspaces/{seg(workspace_id)}/lakehouses"


def matches(listing: Any, name: str) -> list[dict[str, Any]]:
    """The lakehouses of one list answer whose name is `name`, exactly."""
    return [
        row
        for row in _at(listing, "value") or []
        if isinstance(row, Mapping) and row.get("displayName") == name
    ]


#: A list answer with a next page. `fs` reads one page of the lakehouse list,
#: and decides nothing on a part of a list: not even a match on page one.
LIST_CUT = (
    "the lakehouse list of {where} was cut after its first page — "
    "fs decides on no part of a list"
)


def more_pages(listing: Any) -> bool:
    """The list answer has a next page: it is not the whole list."""
    return bool(
        _at(listing, "continuationToken") or _at(listing, "continuationUri")
    )


def operation_of(sent: gate.Sent) -> str | None:
    """The id of the operation a `202` started: its `x-ms-operation-id`
    header, or the segment after `operations` in its `Location`. An id that
    is not a UUID is no id: it goes into a read path."""
    candidate = sent.operation_id
    if not candidate and sent.location:
        segments = urlsplit(sent.location).path.split("/")
        if "operations" in segments:
            index = segments.index("operations") + 1
            candidate = segments[index] if index < len(segments) else None
    if candidate and _OPERATION_ID.fullmatch(candidate):
        return candidate
    return None


def table_failures(result: Any) -> list[str]:
    """One line for each table whose sync failed, with its error code. The
    name and the code are tenant text: redacted."""
    lines = []
    for row in _at(result, "value") or []:
        if _at(row, "status") != TABLE_FAILED:
            continue
        name = _clean(_at(row, "tableName"))
        code = _clean(_at(row, "error", "errorCode") or "no error code")
        lines.append(f"table {name} did not sync ({code})")
    return lines


@dataclass
class SqlSync:
    """The write type of `fs sql-sync`: one lakehouse, by name, in the
    target's workspace. `sleep` is the wait between two polls; tests pass
    their own."""

    lakehouse: str
    sleep: Callable[[float], None] | None = field(default=None, compare=False)
    #: The calls left in the client's budget window, read now. `None` checks
    #: nothing: the command (`cli/sql_sync.py`) always passes one.
    headroom: Callable[[], int] | None = field(default=None, compare=False)

    operation: ClassVar[str] = OPERATION

    @property
    def params(self) -> dict[str, Any]:
        return {"lakehouse": self.lakehouse}

    def _refuse(
        self, message: str, reason: str = REFUSED_LAKEHOUSE
    ) -> gate.GateRefused:
        return gate.GateRefused(reason, f"{message} — nothing was sent.")

    def _room(self) -> int | None:
        """The calls left above the budget's reserve, or `None`."""
        return None if self.headroom is None else self.headroom() - budget.RESERVE

    def _read(self, read: gate.Reader, path: str, what: str) -> Any:
        try:
            return read(path)
        except Exception as exc:  # noqa: BLE001 - a failed read plans nothing
            reason = type(exc).__name__
            raise self._refuse(f"{what} could not be read ({reason})") from None

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        workspace = target.workspace_id
        where = f"{target.profile.name}/{target.workspace}"
        listing = self._read(
            read, lakehouses_path(workspace), f"the lakehouses of {where}"
        )
        if more_pages(listing):
            raise self._refuse(LIST_CUT.format(where=where))
        found = matches(listing, self.lakehouse)
        if not found:
            raise self._refuse(f"{where} has no lakehouse named {self.lakehouse!r}")
        lakehouse_id = str(found[0].get("id") or "")
        lakehouse = self._read(
            read,
            f"{lakehouses_path(workspace)}/{seg(lakehouse_id)}",
            f"the lakehouse {self.lakehouse}",
        )
        endpoint = _at(lakehouse, "properties", "sqlEndpointProperties")
        endpoint_id = _at(endpoint, "id")
        status = _at(endpoint, "provisioningStatus")
        if not endpoint_id or status != ENDPOINT_READY:
            shown = status or "none"
            raise self._refuse(
                f"the SQL endpoint of {self.lakehouse} is not ready ({shown})"
            )
        room = self._room()
        if room is not None and room < NEEDED:
            raise self._refuse(
                f"the call budget of {target.profile.name} has {max(room, 0)} calls "
                f"left above its reserve, and a sync needs {NEEDED}",
                REFUSED_BUDGET,
            )
        return gate.Draft(
            does=f"sync the SQL endpoint of lakehouse {self.lakehouse} with its tables",
            changes=(gate.Change(f"SQL endpoint of {self.lakehouse}", UNKNOWN, AFTER),),
            requests=(
                gate.WriteRequest(
                    "POST",
                    f"/workspaces/{seg(workspace)}/sqlEndpoints/{seg(endpoint_id)}"
                    "/refreshMetadata",
                ),
            ),
            postconditions={"operation": OPERATION_SUCCEEDED, "failed tables": 0},
            revision=f"{lakehouse_id}|{endpoint_id}|{status}",
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        """A `200` is a sync that ended in the call: its table results are
        the answer's body. A `202` is waited on. Any other code is unmet."""
        (answer,) = sent
        if answer.status == 200:
            if _at(answer.body, "value") is None:
                return ["the table results (the answer held none)"]
            return table_failures(answer.body)
        if answer.status != 202:
            return [f"an answer of 200 or 202 (it was {answer.status})"]
        operation = operation_of(answer)
        if operation is None:
            return ["an operation to wait on (the tenant named none)"]
        sleep = self.sleep or _wait

        def ended() -> Any:
            room = self._room()
            if room is not None and room < RESULT_READS + 1:
                return _BUDGET_SPENT
            try:
                state = read(f"/operations/{operation}")
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                if not isinstance(retry_after, (int, float)):
                    raise
                # Throttled: the tenant's wait, inside the caps of `poll`.
                extra = min(float(retry_after), gate.POLL_MAX_INTERVAL)
                if extra > POLL_INTERVAL:
                    sleep(extra - POLL_INTERVAL)
                return None
            if _at(state, "status") in OPERATION_WAITING:
                return None
            return state if isinstance(state, Mapping) else {}

        state = gate.poll(
            ended, attempts=POLL_ATTEMPTS, interval=POLL_INTERVAL, sleep=sleep
        )
        if state is None:
            minutes = round(POLL_ATTEMPTS * POLL_INTERVAL / 60)
            return [f"the end of the operation (still running after {minutes} minutes)"]
        if state is _BUDGET_SPENT:
            return [
                "the end of the operation (the call budget ran out during the "
                "wait: budget spent, nothing was sent again)"
            ]
        status = state.get("status")
        if status is None:
            return [f"operation {OPERATION_SUCCEEDED} (it gave no state)"]
        if status != OPERATION_SUCCEEDED:
            code = _at(state, "error", "errorCode")
            ended_as = _clean(f"{status}, {code}" if code else status)
            return [f"operation {OPERATION_SUCCEEDED} (it ended {ended_as})"]
        return table_failures(read(f"/operations/{operation}/result"))


# -- the Radar row (#146) ---------------------------------------------------

#: The storage mode of a Direct Lake model, as the tenant spells it.
DIRECT_LAKE = "directlake"


@dataclass(frozen=True)
class ModelSource:
    """The source of one semantic model, as a read of its definition will
    give it. No read fills it yet: a model with no source read is `None`."""

    mode: str
    item_type: str | None = None
    workspace_id: str | None = None
    item_id: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class Lakehouse:
    """The lakehouse to sync: where it is, and its name for the plan."""

    workspace_id: str
    lakehouse_id: str
    name: str


def lakehouse_to_sync(source: ModelSource | None) -> Lakehouse | None:
    """The lakehouse whose SQL endpoint a model reads, or `None`: no source
    read, a model that is not Direct Lake, a source that is no lakehouse, or
    a source with a part missing."""
    if source is None or source.mode.replace(" ", "").lower() != DIRECT_LAKE:
        return None
    if (source.item_type or "").lower() != "lakehouse":
        return None
    if not (source.workspace_id and source.item_id and source.name):
        return None
    return Lakehouse(source.workspace_id, source.item_id, source.name)
