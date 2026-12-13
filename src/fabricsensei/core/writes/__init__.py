"""The write types: one small module each (#145, ADR 0004 §5).

A write type has `operation`, `params`, `plan(target, read) -> Draft` and
`verify(plan, read, sent) -> unmet` (`core.gate.WriteType`). `plan` reads the
tenant through `read` (GET only) and declares the change, its requests, its
postconditions and one `does` line. It never sends: the gate does, through
the send step in `fabric/send.py`. Only `cli/gate.py` imports the send step,
and the Radar confirm (#146) calls `cli/gate.py`.

A write type may name its own tenant paths, a `/jobs/instances` path
included: this folder is the one place besides `fabric/client.py` that may
hold one (`tests/test_run_items.py`). Every request path lies under
`/workspaces/<the target's workspace id>/` (the Fabric API) or
`/v1.0/myorg/groups/<the same id>/` (the Power BI API of a model refresh), or
the send step refuses it.

The write types of v0.5: `refresh` (#76, refresh a model), `run` (#76, run an
item now) and `cancel` (#147, cancel a running refresh or run). #148 adds the
SQL endpoint refresh. v0.6: `params` (#150, change the parameters of a model).

This module holds what they share: the paths, the wait on a run that is
going (`--wait` on a collision), and the plain words for a run.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

from fabricsensei.core.gate import POLL_MAX_INTERVAL, GateRefused, Sent
from fabricsensei.core.redact import redact_text
from fabricsensei.core.refresh import (
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    RefreshRun,
)
from fabricsensei.core.runs import STATE_DEDUPED

#: Why a write stopped at plan time, as `unanswered` names it.
REFUSED_RUNNING = "running"
REFUSED_NOTHING_RUNNING = "nothing-running"

#: The waits between two reads while a run that is going blocks a new one
#: (`--wait`): they grow, and they end. About 7 minutes in all.
COLLISION_WAITS: tuple[float, ...] = (5, 10, 20, 40, 60, 60, 60, 60, 60, 60)

#: How the verify waits for a run to show (no `--wait`): a few short reads.
ACCEPT_ATTEMPTS = 6
ACCEPT_INTERVAL = 5.0
#: How the verify waits for a run to end (`--wait`, and a cancel): one read
#: every 60 s, as Radar reads a running item (ADR 0004 §6). One hour at most
#: for `--wait`, five minutes for a cancel. Each read spends one call.
END_ATTEMPTS = 60
END_INTERVAL = 60.0
CANCEL_ATTEMPTS = 5
CANCEL_INTERVAL = 60.0

def stage_calls(*, plan_reads: int, planned: bool, verify_reads: int) -> int:
    """The calls the rest of a run spends, at its stage (`gate.SpendsCalls`):
    before any plan the most one plan reads; after it the plan of the send,
    the one send and `verify_reads`."""
    return plan_reads + (1 + verify_reads if planned else 0)


#: The unmet line of a job the tenant deduped: it started nothing.
DEDUPED = "the tenant deduped the job: a run like it is already going"

#: A run id fs takes from a `Location` header or from a history row: hex
#: digits and dashes. Anything else is never put into a path.
_RUN_ID = re.compile(r"[0-9A-Fa-f-]{8,64}")

#: The words of a run that was cancelled, in a refresh or a job history.
CANCELLED = frozenset({"cancelled", "canceled"})

Sleep = Callable[[float], None]


def seg(value: Any) -> str:
    """One path segment, escaped: an id stays an id."""
    return quote(str(value), safe="")


def powerbi_model(workspace_id: str, dataset_id: str) -> str:
    """The Power BI path of one model, from the root of the Power BI host."""
    return f"/v1.0/myorg/groups/{seg(workspace_id)}/datasets/{seg(dataset_id)}"


def fabric_item(workspace_id: str, item_id: str) -> str:
    """The Fabric path of one item."""
    return f"/workspaces/{seg(workspace_id)}/items/{seg(item_id)}"


def run_id(value: Any) -> str:
    """A run id that may go into a path, or `""`."""
    text = str(value or "").strip()
    return text if _RUN_ID.fullmatch(text) else ""


def id_from_location(location: str | None) -> str:
    """The run id at the end of a `Location` header, or `""`.

    The header is tenant text: only its last path segment is taken, and only
    when it is a run id. fs never reads the URL itself."""
    if not location:
        return ""
    try:
        path = urlsplit(location).path
    except ValueError:
        return ""
    return run_id(path.rstrip("/").rsplit("/", 1)[-1])


def rows_of(payload: Any) -> list[Mapping[str, Any]]:
    """The rows of a list body. A body with no list is no row."""
    rows = payload.get("value") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def running(run: RefreshRun | None) -> bool:
    return run is not None and run.state == STATE_RUNNING


def status_word(run: RefreshRun) -> str:
    """The status of a run for a line fs prints or journals: tenant text,
    so it is cut as a failure payload is (`core.redact`) and kept short."""
    return redact_text(" ".join((run.status or run.state).split()))[:40]


def when(run: RefreshRun) -> str:
    """The start of a run as a person reads it, in UTC."""
    if run.start_utc is None:
        return "no start time"
    return run.start_utc.strftime("%Y-%m-%d %H:%M UTC")


def last_run_words(run: RefreshRun | None, *, never: str) -> str:
    """The `before` of a start: the newest run's status and start time. The
    status is tenant text, so it is cut as every status line is
    (`status_word`): the plan, `--json` and the journal show this value."""
    if run is None:
        return never
    if running(run):
        return f"running since {when(run)}"
    return f"{status_word(run)} · {when(run)}"


def wait_while_running(
    newest: Callable[[], RefreshRun | None],
    *,
    first: RefreshRun | None,
    wait: bool,
    sleep: Sleep,
    what: str,
    scope: str,
) -> RefreshRun | None:
    """The newest run, once nothing is running.

    Without `wait`, a run that is going refuses the write (exit 2). With
    `wait`, fs reads again after each of `COLLISION_WAITS`, on the clock it
    is given, and refuses when the run is still going after the last one.
    """
    current = first
    if not running(current):
        return current
    if not wait:
        raise GateRefused(
            REFUSED_RUNNING,
            f"{what} is running — nothing was sent. Add --wait to start one "
            f"after it, or stop it with `fs cancel {scope}`.",
        )
    for pause in COLLISION_WAITS:
        sleep(pause)
        current = newest()
        if not running(current):
            return current
    minutes = round(sum(COLLISION_WAITS) / 60)
    raise GateRefused(
        REFUSED_RUNNING,
        f"{what} is still running after {minutes} minutes — nothing was sent.",
    )


def patient[T](probe: Callable[[], T | None], sleep: Sleep) -> Callable[[], T | None]:
    """A probe of a verify poll that waits out a throttle: a read the tenant
    throttled with a named wait (`GateRefused.retry_after`) sleeps that
    wait, capped at `POLL_MAX_INTERVAL`, and counts as no answer yet. Any
    other refusal ends the verify."""

    def ask() -> T | None:
        try:
            return probe()
        except GateRefused as exc:
            if exc.retry_after is None:
                raise
            sleep(min(max(exc.retry_after, 0.0), POLL_MAX_INTERVAL))
            return None

    return ask


def first_wait(sent: Sequence[Sent], sleep: Sleep) -> None:
    """The first status read waits for the `Retry-After` the send got."""
    wait = sent[0].retry_after if sent else None
    if wait:
        sleep(float(wait))


def start_unmet(run: RefreshRun, *, noun: str, ended: bool) -> list[str]:
    """What a started run says against the postcondition. A deduped job
    started nothing. Without `--wait` (`ended` false) a run that is going or
    done is accepted, and one that already failed is not. With `--wait` only
    a run that completed is."""
    if run.state == STATE_DEDUPED:
        return [DEDUPED]
    if not ended:
        if run.state == STATE_FAILED:
            return [f"the {noun} started (it ended {status_word(run)})"]
        return []
    if run.state != STATE_OK:
        return [f"the {noun} completed (it ended {status_word(run)})"]
    return []


def find_run(runs: Sequence[RefreshRun], wanted: str) -> RefreshRun | None:
    for run in runs:
        if run.id == wanted:
            return run
    return None


def new_run(runs: Sequence[RefreshRun], before: str) -> RefreshRun | None:
    """The newest run when it is not the run the plan saw newest."""
    if not runs or runs[0].id == before:
        return None
    return runs[0]


def real_sleep(seconds: float) -> None:
    """The real clock of a wait. A test passes its own `sleep` to a write
    type, or replaces `time.sleep`: this looks it up on each call."""
    time.sleep(seconds)
