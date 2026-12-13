"""Deploy one stage of a deployment pipeline (#153): `fs pipeline
<client>/<pipeline> --to <stage>`.

The Fabric API "Deployment Pipelines - Deploy Stage Content": a POST of
`/v1/deploymentPipelines/{pipeline}/deploy` with the body `sourceStageId`,
`targetStageId`, and, when they are given, `items` and `note`. It is a
long-running operation. The source is the stage just before the target.

- **Target.** The gate's target is the TARGET STAGE's workspace: linked to the
  client, a client that allows writes, with writes on. Its stage mark decides
  the `prod` word, never the stage's name. The gate binds the target stage to
  that workspace at each plan (`gate.bind_pipeline`), and the source stage to
  the stage just before it, on a workspace the same client links (only read:
  its write switch may stay off). The send step takes this one POST for that
  pipeline, that source and that target stage only (`fabric/send.py`). The
  source items are read through the pipeline (`/stages/<id>/items`).
- **Plan.** It reads the stage list and the items of the source and the
  target stage. One row for each item that moves: `not in <target>` or
  `in <target>, last deploy <time>` → `from <source>`. Items only in the
  target are left as they are: a `⚠` row names them. `--item` deploys the
  named items only, and binds them in the body, so in the digest. A
  `--note` has its own row, `note: none → <the note>`.
- **Verify.** It waits on the operation (`gate.poll`), then reads the target
  stage items: each item that moved is there, paired with its source item,
  with a new deploy time when it was there before.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from fabricsensei.core import gate, writes
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes.sql_sync import operation_of

OPERATION = "pipeline.deploy"

#: Why a deploy stopped at plan time, as `unanswered` names it.
REFUSED_STAGE = "stage"
REFUSED_ITEM = "item"

#: The most items one deploy takes (the docs of the call).
MAX_ITEMS = 300

#: The longest note the tenant keeps.
NOTE_MAX = 1024

#: The note's own plan row (the v0.7 audit, F4): the body sends it, so the
#: plan shows it, cut as tenant text is and at most `NOTE_SHOWN` cells.
WHAT_NOTE = "note"
NO_NOTE = "none"
NOTE_SHOWN = 80

#: The states of a long-running operation.
SUCCEEDED = "Succeeded"
WAITING = frozenset({"NotStarted", "Running"})

#: The wait: one read every 30 s, 30 minutes at most. `gate.poll` caps both.
POLL_ATTEMPTS = 60
POLL_INTERVAL = 30.0

#: Every line a person sees from this write, besides the gate's.
DOES = "deploy {count} item(s) of pipeline {pipeline} from {source} to {target}"
WHAT = "{name} ({kind})"
NOT_THERE = "not in {stage}"
THERE = "in {stage}, last deploy {when}"
NEVER = "never"
AFTER = "from {stage} ({client}/{workspace}, read)"
ONLY_IN_TARGET = "{count} item(s) only in {stage} are left as they are: {names}"
NOT_MOVING = "{count} other item(s) of {stage} do not move"
FIRST_STAGE = (
    "{stage} is the first stage of the pipeline: no stage deploys to it — "
    "nothing was sent."
)
NO_SOURCE_WORKSPACE = "the stage {stage} has no workspace — nothing was sent."
NOTHING = "the stage {stage} holds no item to deploy — nothing was sent."
TOO_MANY = (
    "{count} items: a deploy takes {limit} at most — pass --item to deploy "
    "fewer. Nothing was sent."
)
NO_ITEM = "the stage {stage} has no item named {name!r} — nothing was sent."
TWO_ITEMS = (
    "{name!r} names more than one item of the stage {stage} — nothing was sent."
)
LIST_CUT = "the {what} list was cut after its first page — nothing was sent."
UNMET_OPERATION = "operation " + SUCCEEDED + " (it ended {status})"
UNMET_WAIT = "the end of the operation (still running after {minutes} minutes)"
UNMET_ANSWER = "an answer of 200 or 202 (it was {status})"
UNMET_NO_OPERATION = "an operation to wait on (the tenant named none)"
UNMET_MISSING = "{name} in {stage} (it is not there)"
UNMET_SAME = "a new deploy of {name} in {stage} (its deploy time did not change)"


def clean(value: Any) -> str:
    """Tenant text as a plan row, `--json` or the journal shows it: one
    line, with every secret, URL, email and host cut (`core.redact`)."""
    return redact_text(" ".join(str(value or "").split()))


def note_words(note: str) -> str:
    """The note as its plan row shows it: one line, cut (`clean`), and at
    most `NOTE_SHOWN` characters, the last one `…` when it was longer."""
    text = clean(note)
    return text if len(text) <= NOTE_SHOWN else text[: NOTE_SHOWN - 1] + "…"


def _text(row: Any, key: str) -> str:
    value = row.get(key) if isinstance(row, Mapping) else None
    return str(value or "").strip()


def items_path(pipeline_id: str, stage_id: str) -> str:
    """The Fabric path of the items of one stage."""
    stages = gate.stages_path(writes.seg(pipeline_id))
    return f"{stages}/{writes.seg(stage_id)}/items"


def deploy_path(pipeline_id: str) -> str:
    """The one write path of a stage deploy."""
    return f"/deploymentPipelines/{writes.seg(pipeline_id)}/deploy"


def _cut(listing: Any) -> bool:
    return isinstance(listing, Mapping) and bool(
        listing.get("continuationToken") or listing.get("continuationUri")
    )


def ordered(stages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The stages by their `order`, first stage first."""

    def order(stage: Mapping[str, Any]) -> int:
        try:
            return int(stage.get("order"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0

    return sorted(stages, key=order)


def source_of(
    stages: Sequence[Mapping[str, Any]], target_id: str
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """`(source, target)`: the target stage by id, and the stage just before
    it. `None` where there is none."""
    rows = ordered(stages)
    for index, stage in enumerate(rows):
        if _text(stage, "id").lower() == target_id.lower():
            return (rows[index - 1] if index else None), stage
    return None, None


def _paired(source: Mapping[str, Any], targets: Sequence[Mapping[str, Any]]):
    """The target item that a source item updates, or `None`."""
    source_id = _text(source, "itemId").lower()
    target_id = _text(source, "targetItemId").lower()
    for row in targets:
        if source_id and _text(row, "sourceItemId").lower() == source_id:
            return row
        if target_id and _text(row, "itemId").lower() == target_id:
            return row
    return None


@dataclass
class StageDeploy:
    """Deploy the stage before `target_stage_id` to it, in one pipeline.

    `pipeline_id`, `source_stage_id` and `target_stage_id` make the gate's
    `PipelineBinding` (`gate.pipeline_of`: this class only). `items` are
    display names of source items: an empty tuple deploys every item of the
    source stage. `sleep` is the wait between two polls; tests pass their
    own."""

    pipeline_id: str
    pipeline: str
    source_stage_id: str
    target_stage_id: str
    target_stage: str
    note: str = ""
    items: tuple[str, ...] = ()
    sleep: Callable[[float], None] | None = field(default=None, compare=False)

    operation: ClassVar[str] = OPERATION

    @property
    def params(self) -> dict[str, Any]:
        return {
            "pipeline_id": self.pipeline_id,
            "pipeline": self.pipeline,
            "source_stage_id": self.source_stage_id,
            "target_stage_id": self.target_stage_id,
            "target_stage": self.target_stage,
            "note": self.note,
            "items": list(self.items),
        }

    def _items(self, read: gate.Reader, stage_id: str, what: str) -> list[Any]:
        listing = read(items_path(self.pipeline_id, stage_id))
        if _cut(listing):
            raise gate.GateRefused(REFUSED_STAGE, LIST_CUT.format(what=what))
        return writes.rows_of(listing)

    def _chosen(
        self, rows: Sequence[Mapping[str, Any]], stage: str
    ) -> list[Mapping[str, Any]]:
        """The source items that move: all, or the ones `--item` names."""
        if not self.items:
            return list(rows)
        chosen = []
        for name in self.items:
            found = [
                row
                for row in rows
                if _text(row, "itemDisplayName").casefold() == name.casefold()
            ]
            if not found:
                raise gate.GateRefused(
                    REFUSED_ITEM, NO_ITEM.format(stage=stage, name=clean(name))
                )
            if len(found) > 1:
                raise gate.GateRefused(
                    REFUSED_ITEM, TWO_ITEMS.format(stage=stage, name=clean(name))
                )
            if found[0] not in chosen:
                chosen.append(found[0])
        return chosen

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        listing = read(gate.stages_path(writes.seg(self.pipeline_id)))
        if _cut(listing):
            raise gate.GateRefused(REFUSED_STAGE, LIST_CUT.format(what="stage"))
        source, stage = source_of(writes.rows_of(listing), self.target_stage_id)
        target_name = clean(_text(stage, "displayName") or self.target_stage)
        if stage is None or source is None:
            raise gate.GateRefused(
                REFUSED_STAGE, FIRST_STAGE.format(stage=target_name)
            )
        source_name = clean(_text(source, "displayName"))
        source_id = _text(source, "id")
        if source_id.lower() != self.source_stage_id.lower():
            raise gate.GateRefused(REFUSED_STAGE, gate.NOT_BEFORE)
        source_ws = _text(source, "workspaceId").lower()
        if not source_ws:
            raise gate.GateRefused(
                REFUSED_STAGE, NO_SOURCE_WORKSPACE.format(stage=source_name)
            )
        linked = {i.lower(): n for n, i in target.profile.workspace_map.items()}
        if source_ws not in linked:
            raise gate.GateRefused(
                gate.REFUSED_WORKSPACE,
                gate.SOURCE_UNLINKED.format(profile=target.profile.name),
            )
        after = AFTER.format(
            stage=source_name, client=target.profile.name, workspace=linked[source_ws]
        )
        from_rows = self._items(read, source_id, "source stage item")
        to_rows = self._items(read, self.target_stage_id, "target stage item")
        moving = self._chosen(from_rows, source_name)
        if not moving:
            raise gate.GateRefused(REFUSED_STAGE, NOTHING.format(stage=source_name))
        if len(moving) > MAX_ITEMS:
            raise gate.GateRefused(
                REFUSED_STAGE, TOO_MANY.format(count=len(moving), limit=MAX_ITEMS)
            )
        changes = []
        expected: dict[str, dict[str, str]] = {}
        for row in sorted(
            moving, key=lambda r: _text(r, "itemDisplayName").casefold()
        ):
            name = clean(_text(row, "itemDisplayName"))
            kind = clean(_text(row, "itemType"))
            pair = _paired(row, to_rows)
            when = _text(pair, "lastDeploymentTime") if pair is not None else ""
            before = (
                NOT_THERE.format(stage=target_name)
                if pair is None
                else THERE.format(stage=target_name, when=clean(when) or NEVER)
            )
            changes.append(
                gate.Change(
                    WHAT.format(name=name, kind=kind),
                    before,
                    after,
                )
            )
            expected[_text(row, "itemId")] = {
                "name": name,
                "before": when if pair is not None else "",
                "there": "yes" if pair is not None else "",
            }
        warnings = []
        paired_ids = {
            _text(_paired(row, to_rows), "itemId").lower()
            for row in from_rows
            if _paired(row, to_rows) is not None
        }
        alone = sorted(
            clean(_text(row, "itemDisplayName"))
            for row in to_rows
            if _text(row, "itemId").lower() not in paired_ids
        )
        if alone:
            warnings.append(
                ONLY_IN_TARGET.format(
                    count=len(alone), stage=target_name, names=", ".join(alone[:5])
                    + (", …" if len(alone) > 5 else "")
                )
            )
        if len(moving) < len(from_rows):
            warnings.append(
                NOT_MOVING.format(count=len(from_rows) - len(moving), stage=source_name)
            )
        body: dict[str, Any] = {
            "sourceStageId": source_id,
            "targetStageId": self.target_stage_id,
        }
        # The items the plan showed, by id, a whole stage too: an item added
        # to the stage after the plan does not ride along.
        body["items"] = [
            {
                "sourceItemId": _text(row, "itemId"),
                "itemType": _text(row, "itemType"),
            }
            for row in moving
        ]
        if self.note:
            body["note"] = self.note
            changes.append(gate.Change(WHAT_NOTE, NO_NOTE, note_words(self.note)))
        return gate.Draft(
            does=DOES.format(
                count=len(moving),
                pipeline=clean(self.pipeline),
                source=source_name,
                target=target_name,
            ),
            changes=tuple(changes),
            requests=(
                gate.WriteRequest("POST", deploy_path(self.pipeline_id), body),
            ),
            postconditions={"operation": SUCCEEDED, "items": expected},
            revision=f"{source_id}|{_text(source, 'workspaceId')}",
            warnings=tuple(warnings),
        )

    def _wait(self, read: gate.Reader, answer: gate.Sent) -> list[str]:
        """The operation's end: `[]` when it reached `Succeeded`."""
        if answer.status == 200:
            status = _text(answer.body, "status")
            if status != SUCCEEDED:
                return [UNMET_OPERATION.format(status=clean(status) or "no state")]
            return []
        if answer.status != 202:
            return [UNMET_ANSWER.format(status=answer.status)]
        operation = operation_of(answer)
        if operation is None:
            return [UNMET_NO_OPERATION]
        sleep = self.sleep or writes.real_sleep
        writes.first_wait((answer,), sleep)

        def ended() -> Mapping[str, Any] | None:
            state = read(f"/operations/{operation}")
            if _text(state, "status") in WAITING:
                return None
            return state if isinstance(state, Mapping) else {}

        state = gate.poll(
            writes.patient(ended, sleep),
            attempts=POLL_ATTEMPTS,
            interval=POLL_INTERVAL,
            sleep=sleep,
        )
        if state is None:
            minutes = round(POLL_ATTEMPTS * POLL_INTERVAL / 60)
            return [UNMET_WAIT.format(minutes=minutes)]
        status = _text(state, "status")
        if status != SUCCEEDED:
            error = state.get("error") if isinstance(state, Mapping) else None
            code = _text(error, "errorCode")
            ended_as = f"{status}, {code}" if code else status
            return [UNMET_OPERATION.format(status=clean(ended_as) or "no state")]
        return []

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        (answer,) = sent
        unmet = self._wait(read, answer)
        if unmet:
            return unmet
        rows = self._items(read, self.target_stage_id, "target stage item")
        stage = clean(self.target_stage)
        expected = plan.draft.postconditions.get("items") or {}
        for item_id, want in sorted(expected.items(), key=lambda kv: kv[1]["name"]):
            pair = _paired({"itemId": item_id}, rows)
            if pair is None:
                unmet.append(UNMET_MISSING.format(name=want["name"], stage=stage))
            elif want["there"] and _text(pair, "lastDeploymentTime") == want["before"]:
                unmet.append(UNMET_SAME.format(name=want["name"], stage=stage))
        return unmet
