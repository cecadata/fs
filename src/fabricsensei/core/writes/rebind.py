"""Rebind a report to another model (#151): `fs rebind <client>/<report>
--to <client>[/<workspace>]/<model>`.

The Power BI API "Reports - Rebind Report In Group": a POST of
`/v1.0/myorg/groups/{workspace}/reports/{report}/Rebind` with the body
`{"datasetId": <the new model>}`. A paginated report takes no rebind. A
model in another workspace makes a shared model in the report's workspace,
and a live-connection report loses its live connection (the docs of the
call say both).

- **Target.** The gate's target is the REPORT's workspace: the write lands
  there. The new model may sit in another linked workspace of the same
  client (same profile, so same tenant). Those workspaces are only read
  (`reads_in`, bound into the digest by the gate), so their write switch may
  stay off; the plan says so.
- **Plan.** It reads the report ("Reports - Get Report In Group": its
  `datasetId`), the model it reads now, and the new model ("Datasets - Get
  Dataset In Group"). The documented report has no `datasetWorkspaceId`:
  when the tenant names one, the old model is read there; else in the
  report's workspace, then in each `reads_in` workspace. Only a `404` means
  "not here"; any other failed read refuses the plan (`read`). A model found
  nowhere reads `workspace unknown`, never a guessed workspace.
- **Rows.** `model`: old name (workspace) → new name (workspace), and
  `model id`: old id → new id, so the journal keeps the old model id. Names
  are tenant text: cut by `core.redact`. The same model is "already in the
  planned state".
- **Warnings.** Across workspaces: the report reads a model there, and a
  shared model is made in the report's workspace. Always: a live-connection
  report loses its live connection (no documented read shows a live
  connection), and visuals can break (no GET gives the tables of a model
  that is not a push model).
- **Verify.** It reads the report back: its `datasetId` is the new model.

`client_models` and `default_reads_in` serve both the command and the v0.6
model picker of the Radar pane.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from fabricsensei.core import writes
from fabricsensei.core.gate import (
    REFUSED_WORKSPACE,
    Change,
    Draft,
    GateRefused,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
)
from fabricsensei.core.profiles import Profile
from fabricsensei.core.redact import redact_text

OPERATION = "report.rebind"

#: Why a rebind stopped at plan time, as `unanswered` names it.
REFUSED_REPORT = "report"

#: The item type of a report, and of a paginated report, in the Fabric item
#: list and in `reportType` of the Power BI report.
REPORT_TYPE = "Report"
PAGINATED = "PaginatedReport"
REPORT_TYPES = frozenset({REPORT_TYPE.casefold(), PAGINATED.casefold()})
#: The item type of a model in the Fabric item list.
MODEL_TYPE = "SemanticModel"

#: The status of a read that found nothing: the only failure that means gone.
NOT_FOUND_STATUS = 404

#: Every line a person sees from this write, besides the gate's.
DOES = "rebind report {report} to model {model}"
WHAT_MODEL = "model"
WHAT_MODEL_ID = "model id"
MODEL_IN = "{model} ({workspace})"
UNLINKED = "model {model_id} (a workspace {client} does not link)"
GONE = "model {model_id} ({workspace}, not found)"
NOWHERE = "model {model_id} (workspace unknown)"
OTHER_WORKSPACE = (
    "the report reads a model in {workspace} — fs only reads {workspace}, "
    "so its writes may stay off"
)
SHARED = "a rebind across workspaces makes a shared model in the report's workspace"
LIVE = (
    "a live-connection report loses its live connection and binds to the "
    "model directly"
)
VISUALS = (
    "visuals can break when the two models' tables differ — "
    "fs cannot compare them with a read"
)
NO_PAGINATED = "{report} is a paginated report: it takes no rebind — nothing was sent."
NOT_READABLE = (
    "the model's workspace {workspace!r} is not a linked workspace of {client} "
    "— nothing was sent."
)
NO_MODEL = "the report names no model — nothing was sent."
UNMET = "the report reads model {model} (it reads {got})"


def clean(value: Any) -> str:
    """Tenant text as a plan row, `--json` or the journal shows it: one
    line, with every secret, URL, email and host cut (`core.redact`)."""
    return redact_text(" ".join(str(value or "").split()))


def report_path(workspace_id: str, report_id: str) -> str:
    """The Power BI path of one report."""
    group = f"/v1.0/myorg/groups/{writes.seg(workspace_id)}"
    return f"{group}/reports/{writes.seg(report_id)}"


def _text(payload: Any, key: str) -> str:
    value = payload.get(key) if isinstance(payload, Mapping) else None
    return str(value or "").strip()


def _same(left: str, right: str) -> bool:
    return left.casefold() == right.casefold()


def is_report(item_type: Any) -> bool:
    """A report or a paginated report: the plan refuses the second."""
    return str(item_type or "").casefold() in REPORT_TYPES


# -- the model list, for the command and the model picker -------------------


@dataclass(frozen=True)
class ModelChoice:
    """One model of the client: the linked workspace it is in, and its id."""

    workspace: str
    workspace_id: str
    model_id: str
    name: str


def default_reads_in(profile: Profile, report_workspace: str) -> tuple[str, ...]:
    """The workspaces a rebind of a report in `report_workspace` reads in:
    every other linked workspace of the client, by linked name, sorted."""
    return tuple(
        name for name in sorted(profile.workspace_map) if name != report_workspace
    )


def client_models(
    profile: Profile,
    items: Callable[[str], Sequence[Mapping[str, Any]]],
    *,
    workspace: str | None = None,
) -> tuple[ModelChoice, ...]:
    """Every model in the linked workspaces of `profile` (or in the one
    `workspace` names), sorted by workspace then name. `items` gives the
    item rows of one workspace id; `core/` reads no tenant itself."""
    linked = sorted(profile.workspace_map.items())
    if workspace is not None:
        linked = [(name, i) for name, i in linked if workspace in (name, i)]
    found = [
        ModelChoice(name, workspace_id, str(row.get("id") or ""),
                    str(row.get("displayName") or ""))
        for name, workspace_id in linked
        for row in items(workspace_id)
        if str(row.get("type") or "").casefold() == MODEL_TYPE.casefold()
    ]  # fmt: skip
    return tuple(sorted(found, key=lambda m: (m.workspace, m.name.casefold())))


# -- the write type ---------------------------------------------------------


@dataclass
class Rebind:
    """Rebind one report, in the target workspace, to one model.

    `model_workspace` is the linked name of the new model's workspace.
    `reads_in` is every other linked workspace the plan may GET in
    (`default_reads_in`): the old model may sit in any of them."""

    report_id: str
    report: str
    model_id: str
    model: str
    model_workspace: str
    reads_in: tuple[str, ...] = ()
    report_type: str = REPORT_TYPE

    operation: ClassVar[str] = OPERATION

    @property
    def params(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "report": self.report,
            "model_id": self.model_id,
            "model": self.model,
            "model_workspace": self.model_workspace,
            "report_type": self.report_type,
        }

    def _readable(self, target: Target) -> dict[str, str]:
        """Workspace id → linked name: the target first, then `reads_in`."""
        linked = target.profile.workspace_map
        names = [target.workspace, *self.reads_in]
        return {linked[name]: name for name in names if linked.get(name)}

    def _model_name(self, read: Reader, workspace_id: str, model_id: str) -> str | None:
        """The model's name, or `None` when the tenant answers `404`. Any
        other failed read stops the plan."""
        try:
            model = read(writes.powerbi_model(workspace_id, model_id))
        except GateRefused as exc:
            if exc.status == NOT_FOUND_STATUS:
                return None
            raise
        return _text(model, "name") or model_id

    def _old_model(
        self, target: Target, read: Reader, model_id: str, named: str
    ) -> str:
        """The model the report reads now, as a person reads it. `named` is
        the `datasetWorkspaceId` of the report, or `""`."""
        readable = self._readable(target)
        if named:
            name = next((n for i, n in readable.items() if _same(i, named)), None)
            if name is None:
                return UNLINKED.format(model_id=model_id, client=target.profile.name)
            places = [(named, name)]
        else:
            places = list(readable.items())
        for workspace_id, name in places:
            found = self._model_name(read, workspace_id, model_id)
            if found is not None:
                return MODEL_IN.format(model=clean(found), workspace=name)
        if named:
            return GONE.format(model_id=model_id, workspace=places[0][1])
        return NOWHERE.format(model_id=model_id)

    def plan(self, target: Target, read: Reader) -> Draft:
        workspace_id = target.workspace_id
        paginated = GateRefused(
            REFUSED_REPORT, NO_PAGINATED.format(report=clean(self.report))
        )
        if _same(self.report_type, PAGINATED):
            raise paginated
        report = read(report_path(workspace_id, self.report_id))
        if _same(_text(report, "reportType"), PAGINATED):
            raise paginated
        old_id = _text(report, "datasetId")
        if not old_id:
            raise GateRefused(REFUSED_REPORT, NO_MODEL)
        new_workspace_id = target.profile.workspace_map.get(self.model_workspace, "")
        if new_workspace_id not in self._readable(target):
            raise GateRefused(
                REFUSED_WORKSPACE,
                NOT_READABLE.format(
                    client=target.profile.name, workspace=self.model_workspace
                ),
            )
        new = read(writes.powerbi_model(new_workspace_id, self.model_id))
        new_text = MODEL_IN.format(
            model=clean(_text(new, "name") or self.model),
            workspace=self.model_workspace,
        )
        noop = _same(old_id, self.model_id)
        named = _text(report, "datasetWorkspaceId")
        old_text = new_text if noop else self._old_model(target, read, old_id, named)
        warnings = [LIVE, VISUALS]
        if self.model_workspace != target.workspace:
            warnings[:0] = [
                OTHER_WORKSPACE.format(workspace=self.model_workspace), SHARED
            ]
        path = f"{report_path(workspace_id, self.report_id)}/Rebind"
        return Draft(
            does=DOES.format(report=clean(self.report), model=clean(self.model)),
            changes=(
                Change(WHAT_MODEL, old_text, new_text),
                Change(
                    WHAT_MODEL_ID,
                    self.model_id if noop else clean(old_id),
                    self.model_id,
                ),
            ),
            requests=(WriteRequest("POST", path, {"datasetId": self.model_id}),),
            postconditions={"datasetId": self.model_id},
            revision=f"{old_id}|{named}",
            warnings=() if noop else tuple(warnings),
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> Sequence[str]:
        report = read(report_path(plan.target.workspace_id, self.report_id))
        got = _text(report, "datasetId")
        if _same(got, self.model_id):
            return []
        return [UNMET.format(model=clean(self.model), got=clean(got) or "no model")]
