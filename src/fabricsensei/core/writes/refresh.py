"""Refresh a model now (#76): `fs refresh run <client>/<model> [--wait]`.

The Power BI API "Datasets - Refresh Dataset In Group": a POST of
`/v1.0/myorg/groups/{workspace}/datasets/{model}/refreshes`.

- **Plan.** Before: the status and the start time of the newest refresh.
  After: a refresh starts. A refresh that is going blocks a new one: without
  `--wait` the plan refuses it (exit 2), with `--wait` it reads again on a
  growing wait until the refresh ended (`writes.wait_while_running`).
- **Pro workspace.** A workspace on no capacity takes 8 refreshes a day, the
  scheduled ones included, and no enhanced refresh. The plan says so with a
  warning row, and the body is the plain one (`notifyOption` only).
- **On a capacity** the body is an enhanced refresh (`type: Full`): the
  tenant answers with a `Location` that names the new refresh.
- **Verify.** The new refresh is found in the refresh history: by the id of
  its `Location`, or as a newest run that the plan did not see. Without
  `--wait` that is the postcondition: the refresh was accepted. With `--wait`
  the verify waits, on the gate's bounded `poll`, for it to end `Completed`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fabricsensei.core import writes
from fabricsensei.core.gate import (
    Change,
    Draft,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
    poll,
)
from fabricsensei.core.refresh import RefreshRun, parse_refresh_history

OPERATION = "model.refresh"

#: The warning row of the plan for a workspace on no capacity.
PRO_WARNING = "Pro workspace: 8 refreshes a day"

#: The body on a Pro workspace: the plain refresh, no mail.
PRO_BODY = {"notifyOption": "NoNotification"}
#: The body on a capacity: any key but `notifyOption` makes the refresh an
#: enhanced one, which the tenant names in its `Location`.
ENHANCED_BODY = {"type": "Full"}

#: How many runs of the history the plan and the verify read.
HISTORY_TOP = 10

#: The reads of one plan with no wait: the history and the workspace.
PLAN_READS = 2


def history(read: Reader, workspace_id: str, dataset_id: str) -> tuple[RefreshRun, ...]:
    """The newest refresh runs of one model, newest first."""
    path = f"{writes.powerbi_model(workspace_id, dataset_id)}/refreshes"
    return parse_refresh_history(writes.rows_of(read(f"{path}?$top={HISTORY_TOP}")))


def on_capacity(read: Reader, workspace_id: str) -> bool:
    """Whether the workspace runs on a capacity. A workspace the Fabric API
    names no `capacityId` for is a Pro workspace."""
    workspace = read(f"/workspaces/{writes.seg(workspace_id)}")
    return isinstance(workspace, Mapping) and bool(workspace.get("capacityId"))


def first(runs: Sequence[RefreshRun]) -> RefreshRun | None:
    return runs[0] if runs else None


@dataclass
class RefreshModel:
    """Start a refresh of one model. `scope` is the scope the person typed,
    for a message only."""

    dataset_id: str
    model: str
    scope: str
    wait: bool = False
    sleep: writes.Sleep = writes.real_sleep
    operation: str = OPERATION
    #: Whether a plan ran: the budget check of the send counts the rest.
    planned: bool = field(default=False, compare=False)

    @property
    def params(self) -> dict[str, Any]:
        return {"dataset_id": self.dataset_id, "model": self.model, "wait": self.wait}

    @property
    def calls(self) -> int:
        """The most calls the rest of this run spends (`gate.SpendsCalls`):
        a plan reads the history and the workspace, and with `--wait` once
        more after each wait on a refresh that is going; then the send and
        the reads until the refresh is accepted. The end polls of `--wait`
        are not held: the verify stops at the reserve (`budget spent`)."""
        reads = PLAN_READS + (len(writes.COLLISION_WAITS) if self.wait else 0)
        return writes.stage_calls(
            plan_reads=reads, planned=self.planned, verify_reads=writes.ACCEPT_ATTEMPTS
        )

    def plan(self, target: Target, read: Reader) -> Draft:
        self.planned = True
        workspace_id = target.workspace_id
        newest = writes.wait_while_running(
            lambda: first(history(read, workspace_id, self.dataset_id)),
            first=first(history(read, workspace_id, self.dataset_id)),
            wait=self.wait,
            sleep=self.sleep,
            what=f"a refresh of {self.model}",
            scope=self.scope,
        )
        capacity = on_capacity(read, workspace_id)
        path = f"{writes.powerbi_model(workspace_id, self.dataset_id)}/refreshes"
        return Draft(
            does=f"start a refresh of {self.model}",
            changes=(
                Change(
                    "refresh",
                    writes.last_run_words(newest, never="never refreshed"),
                    "a refresh starts",
                ),
            ),
            requests=(
                WriteRequest("POST", path, ENHANCED_BODY if capacity else PRO_BODY),
            ),
            postconditions={
                "refresh": "completed" if self.wait else "accepted",
                "after": newest.id if newest else "",
            },
            revision=f"{newest.id}:{newest.status}" if newest else "",
            warnings=() if capacity else (PRO_WARNING,),
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        workspace_id = plan.target.workspace_id
        return verify_start(
            lambda: history(read, workspace_id, self.dataset_id),
            plan=plan,
            sent=sent,
            wait=self.wait,
            sleep=self.sleep,
            noun="refresh",
        )


def verify_start(
    runs: Callable[[], Sequence[RefreshRun]],
    *,
    plan: Plan,
    sent: tuple[Sent, ...],
    wait: bool,
    sleep: writes.Sleep,
    noun: str,
) -> list[str]:
    """The verify of a start, a refresh or a run: the new run is in the
    history and did not fail at once (accepted), and with `wait` it ended
    well (completed). The first read waits for the send's `Retry-After`. A
    deduped job ends the verify at once. A throttled read waits and reads
    again (`writes.patient`)."""
    before = str(plan.draft.postconditions.get("after", ""))
    wanted = writes.id_from_location(sent[0].location) if sent else ""
    writes.first_wait(sent, sleep)

    def found() -> RefreshRun | None:
        seen = runs()
        return writes.find_run(seen, wanted) if wanted else writes.new_run(seen, before)

    if not wait:
        accepted = poll(
            writes.patient(found, sleep),
            attempts=writes.ACCEPT_ATTEMPTS,
            interval=writes.ACCEPT_INTERVAL,
            sleep=sleep,
        )
        if accepted is None:
            return [f"a new {noun} in the history"]
        return writes.start_unmet(accepted, noun=noun, ended=False)

    def ended() -> RefreshRun | None:
        run = found()
        return run if run is not None and not writes.running(run) else None

    run = poll(
        writes.patient(ended, sleep),
        attempts=writes.END_ATTEMPTS,
        interval=writes.END_INTERVAL,
        sleep=sleep,
    )
    if run is None:
        return [f"the {noun} ended within an hour"]
    return writes.start_unmet(run, noun=noun, ended=True)
