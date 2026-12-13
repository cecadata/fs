"""Cancel a running refresh or run (#147): `fs cancel <client>/<name>`.

- A model: the Power BI API "Datasets - Cancel Refresh In Group", a DELETE of
  `/v1.0/myorg/groups/{workspace}/datasets/{model}/refreshes/{refreshId}`.
  The refresh id is the `requestId` of the running refresh in the history.
  This is the one DELETE the send step takes (`fabric/send.py`).
- A run item: the Fabric API "Job Scheduler - Cancel Item Job Instance", a
  POST of `/workspaces/{workspace}/items/{item}/jobs/instances/{id}/cancel`.

**Nothing running is a refusal at plan time:** exit 2, a plain line, no plan
hash and no request. A cancel of a run that already ended is no write.

**Verify:** the run ended as cancelled. The verify reads the history again,
on the gate's bounded `poll`, until the run is not running. A run that ended
any other way, or that is still running, is not verified: exit 2.

**A run item Fabric stopped reads `Completed`.** Fabric marks a notebook job
it stopped on a cancel `Completed`, not `Cancelled` (live, v1.0). So the
cancel of a run item also verifies on `Completed` with an end time after the
cancel was sent (`Sent.sent_utc`), and the done line says so in one plain
line (`STOPPED_NOTE`). `Completed` before the send, or with no end time, and
`Failed` stay unmet. A model refresh keeps the strict rule.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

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
from fabricsensei.core.refresh import STATE_OK, RefreshRun
from fabricsensei.core.writes import refresh as refresh_write
from fabricsensei.core.writes import run as run_write

#: Why a cancel stopped: the running run names no id fs can put in a path.
REFUSED_RUN_ID = "run-id"

#: The note of a run item that Fabric marks `Completed` after a cancel.
STOPPED_NOTE = (
    "Fabric reports a stopped {word} as Completed: this run ended after the "
    "cancel was sent, so fs takes it as cancelled."
)

#: The `refreshType` of a refresh the enhanced API started.
ENHANCED = "ViaEnhancedApi"
#: The plan's warning for any other refresh: the tenant's docs do not say it
#: takes the cancel of one (open decision of #147).
NOT_ENHANCED = (
    "this refresh did not start through the enhanced API — "
    "the tenant can refuse the cancel"
)


def _running(newest: RefreshRun | None, *, name: str, noun: str) -> str:
    """The id of the run that is going, or the refusal of plan time."""
    if not writes.running(newest):
        raise GateRefused(
            writes.REFUSED_NOTHING_RUNNING,
            f"nothing is running on {name} — nothing to cancel.",
        )
    assert newest is not None
    run_id = writes.run_id(newest.id)
    if not run_id:
        raise GateRefused(
            REFUSED_RUN_ID,
            f"the running {noun} of {name} names no id fs can cancel — "
            "nothing was sent.",
        )
    return run_id


def _draft(
    newest: RefreshRun,
    run_id: str,
    *,
    does: str,
    what: str,
    request: WriteRequest,
    warnings: tuple[str, ...] = (),
) -> Draft:
    return Draft(
        does=does,
        changes=(Change(what, f"running since {writes.when(newest)}", "cancelled"),),
        requests=(request,),
        postconditions={"run": run_id, "ended": "cancelled"},
        revision=f"{run_id}:{newest.status}",
        warnings=warnings,
    )


def stopped_after(run: RefreshRun, sent: Sequence[Sent]) -> bool:
    """A run that ended `Completed` after the cancel was sent: how Fabric
    reports a job instance it stopped on a cancel (live, v1.0: a notebook
    cancelled at 20:16:04Z ended 20:16:19Z `Completed`, no failure reason).
    Fails closed: no end time or no send time is no stop."""
    left = sent[0].sent_utc if sent else None
    return (
        run.state == STATE_OK
        and run.end_utc is not None
        and left is not None
        and run.end_utc > left
    )


def verify_cancel(
    history: Callable[[], Sequence[RefreshRun]],
    *,
    plan: Plan,
    sent: tuple[Sent, ...],
    sleep: writes.Sleep,
    noun: str,
    stopped_word: str = "",
) -> tuple[list[str], str]:
    """The run the plan saw is no longer running, and it ended cancelled:
    the unmet lines and the note of a pass. The first read waits for the
    send's `Retry-After`.

    `stopped_word` (a run item, its plain word: `notebook`): a run that
    ended `Completed` after the cancel was sent is cancelled too, with
    `STOPPED_NOTE` as the note. A model refresh passes none and keeps the
    strict rule: only `Cancelled`."""
    run_id = str(plan.draft.postconditions["run"])
    writes.first_wait(sent, sleep)

    def ended() -> RefreshRun | None:
        run = writes.find_run(history(), run_id)
        return run if run is not None and not writes.running(run) else None

    run = poll(
        writes.patient(ended, sleep),
        attempts=writes.CANCEL_ATTEMPTS,
        interval=writes.CANCEL_INTERVAL,
        sleep=sleep,
    )
    if run is None:
        return [f"the {noun} ended as cancelled (it is still running)"], ""
    if run.status.strip().casefold() in writes.CANCELLED:
        return [], ""
    word = writes.status_word(run)
    if stopped_word and run.state == STATE_OK:
        if stopped_after(run, sent):
            return [], STOPPED_NOTE.format(word=stopped_word)
        return [
            f"the {noun} ended as cancelled (it ended {word} before the cancel "
            "was sent)"
        ], ""
    return [f"the {noun} ended as cancelled (it ended {word})"], ""


def cancel_calls(planned: bool) -> int:
    """The most calls the rest of a cancel spends (`gate.SpendsCalls`): a
    plan reads the history once; then the send and the verify polls."""
    return writes.stage_calls(
        plan_reads=1, planned=planned, verify_reads=writes.CANCEL_ATTEMPTS
    )


@dataclass
class CancelRefresh:
    """Cancel the running refresh of one model."""

    dataset_id: str
    model: str
    sleep: writes.Sleep = writes.real_sleep
    operation: str = "model.cancel"
    #: Whether a plan ran: the budget check of the send counts the rest.
    planned: bool = field(default=False, compare=False)

    @property
    def params(self) -> dict[str, Any]:
        return {"dataset_id": self.dataset_id, "model": self.model}

    @property
    def calls(self) -> int:
        return cancel_calls(self.planned)

    def plan(self, target: Target, read: Reader) -> Draft:
        self.planned = True
        workspace_id = target.workspace_id
        newest = refresh_write.first(
            refresh_write.history(read, workspace_id, self.dataset_id)
        )
        run_id = _running(newest, name=self.model, noun="refresh")
        assert newest is not None
        model = writes.powerbi_model(workspace_id, self.dataset_id)
        return _draft(
            newest,
            run_id,
            does=f"cancel the running refresh of {self.model}",
            what="refresh",
            request=WriteRequest("DELETE", f"{model}/refreshes/{run_id}"),
            warnings=() if newest.refresh_type == ENHANCED else (NOT_ENHANCED,),
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        workspace_id = plan.target.workspace_id
        unmet, _ = verify_cancel(
            lambda: refresh_write.history(read, workspace_id, self.dataset_id),
            plan=plan,
            sent=sent,
            sleep=self.sleep,
            noun="refresh",
        )
        return unmet


@dataclass
class CancelRun:
    """Cancel the running job instance of one run item."""

    item_id: str
    item: str
    item_type: str
    sleep: writes.Sleep = writes.real_sleep
    operation: str = "item.cancel"
    #: The note of a verify that passed on `Completed` (`gate.note_of`).
    verified_note: str = field(default="", compare=False)
    #: Whether a plan ran: the budget check of the send counts the rest.
    planned: bool = field(default=False, compare=False)

    @property
    def params(self) -> dict[str, Any]:
        return {"item_id": self.item_id, "item": self.item}

    @property
    def calls(self) -> int:
        return cancel_calls(self.planned)

    def plan(self, target: Target, read: Reader) -> Draft:
        self.planned = True
        workspace_id = target.workspace_id
        newest = refresh_write.first(
            run_write.history(read, workspace_id, self.item_id)
        )
        run_id = _running(newest, name=self.item, noun="run")
        assert newest is not None
        item = writes.fabric_item(workspace_id, self.item_id)
        word = runs.type_word(self.item_type)
        return _draft(
            newest,
            run_id,
            does=f"cancel the running run of {self.item} ({word})",
            what="run",
            request=WriteRequest(
                "POST", f"{item}/jobs/instances/{writes.seg(run_id)}/cancel"
            ),
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        workspace_id = plan.target.workspace_id
        unmet, self.verified_note = verify_cancel(
            lambda: run_write.history(read, workspace_id, self.item_id),
            plan=plan,
            sent=sent,
            sleep=self.sleep,
            noun="run",
            stopped_word=runs.type_word(self.item_type),
        )
        return unmet
