"""Run an item now (#76): `fs run <client>/<item> [--wait]`.

The Fabric API "Job Scheduler - Run On Demand Item Job": a POST of
`/workspaces/{workspace}/items/{item}/jobs/{jobType}/instances`, with no
body. The tenant answers `202` with a `Location` that names the new job
instance.

The five run items of v0.4 and their job types are `core.runs.JOB_TYPES`:
a notebook `RunNotebook`, a pipeline `Pipeline`, a Dataflow Gen2 `Execute`, a
Spark job definition `sparkjob`, a copy job `Execute`.

The plan, the wait on a run that is going and the verify are the ones of a
model refresh (`core/writes/refresh.py`), on the job history.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fabricsensei.core import runs, writes
from fabricsensei.core.gate import (
    Change,
    Draft,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
)
from fabricsensei.core.refresh import RefreshRun
from fabricsensei.core.writes.refresh import first, verify_start

OPERATION = "item.run"


def history(
    read: Reader, workspace_id: str, item_id: str, *, deduped: bool = False
) -> tuple[RefreshRun, ...]:
    """The job instances of one run item, newest first. The verify of a
    start keeps a deduped job (`deduped=True`): it says the job did not
    start."""
    path = f"{writes.fabric_item(workspace_id, item_id)}/jobs/instances"
    return runs.parse_job_instances(writes.rows_of(read(path)), deduped=deduped)


@dataclass
class RunItem:
    """Start a run of one run item. `item_type` is the type the Fabric item
    list names (`Notebook`, `DataPipeline`, ...)."""

    item_id: str
    item: str
    item_type: str
    scope: str
    wait: bool = False
    sleep: writes.Sleep = writes.real_sleep
    operation: str = OPERATION
    #: Whether a plan ran: the budget check of the send counts the rest.
    planned: bool = field(default=False, compare=False)

    def __post_init__(self) -> None:
        if runs.job_type(self.item_type) is None:
            raise ValueError(f"{self.item_type!r} is no run item")

    @property
    def job_type(self) -> str:
        return runs.job_type(self.item_type) or ""

    @property
    def params(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "item": self.item,
            "job_type": self.job_type,
            "wait": self.wait,
        }

    @property
    def calls(self) -> int:
        """The most calls the rest of this run spends, as a refresh counts
        them (`RefreshModel.calls`): a plan reads the job history only."""
        reads = 1 + (len(writes.COLLISION_WAITS) if self.wait else 0)
        return writes.stage_calls(
            plan_reads=reads, planned=self.planned, verify_reads=writes.ACCEPT_ATTEMPTS
        )

    def plan(self, target: Target, read: Reader) -> Draft:
        self.planned = True
        workspace_id = target.workspace_id
        word = runs.type_word(self.item_type)
        newest = writes.wait_while_running(
            lambda: first(history(read, workspace_id, self.item_id)),
            first=first(history(read, workspace_id, self.item_id)),
            wait=self.wait,
            sleep=self.sleep,
            what=f"a run of {self.item}",
            scope=self.scope,
        )
        item = writes.fabric_item(workspace_id, self.item_id)
        return Draft(
            does=f"start a run of {self.item} ({word})",
            changes=(
                Change(
                    "run",
                    writes.last_run_words(newest, never="never run"),
                    "a run starts",
                ),
            ),
            requests=(
                WriteRequest(
                    "POST", f"{item}/jobs/{writes.seg(self.job_type)}/instances"
                ),
            ),
            postconditions={
                "run": "completed" if self.wait else "accepted",
                "after": newest.id if newest else "",
            },
            revision=f"{newest.id}:{newest.status}" if newest else "",
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        workspace_id = plan.target.workspace_id
        return verify_start(
            lambda: history(read, workspace_id, self.item_id, deduped=True),
            plan=plan,
            sent=sent,
            wait=self.wait,
            sleep=self.sleep,
            noun="run",
        )
