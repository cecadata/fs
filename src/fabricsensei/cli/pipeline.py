"""`fs pipeline` (#153): the deployment pipelines of a client, and the deploy
of one stage through the write gate (`cli/gate.py`). No screen.

- `fs pipeline [<client>]`: a read. The pipelines the account can see that
  have a stage on a linked workspace of the client, each with its stages in
  order and the workspace of each stage.
- `fs pipeline <client>/<pipeline>`: the same, for one pipeline.
- `fs pipeline <client>/<pipeline> --to <stage>`: a write. The stage is named
  by its name or its order number. The source is the stage before it. The
  gate's target is the target stage's workspace: it must be a linked
  workspace of the client, with writes on. Its stage mark decides `prod`.

The gate's checks of the tenant and the `read_only` flag run before the
pipeline list is read, so a refused tenant is not read at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, app_context
from fabricsensei.cli.render import console, emit_json, safe_text, unanswered
from fabricsensei.cli.tokens import GLYPH_FAIL
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.core.writes import stage_deploy
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: What `unanswered` names when the command stops before the gate.
UNANSWERED_SCOPE = "scope"
UNANSWERED_PROFILE = "profile"
UNANSWERED_READ = "read"
UNANSWERED_PIPELINE = "pipeline"
UNANSWERED_AMBIGUOUS = "ambiguous"
UNANSWERED_STAGE = "stage"

#: Every line a person sees from this command, besides the gate's and the
#: write type's (`core/writes/stage_deploy.py`).
BAD_SCOPE = "invalid scope {scope!r}: expected <client> or <client>/<pipeline>."
NO_CLIENT = "name a client: `fs pipeline <client>`."
TO_NEEDS_PIPELINE = (
    "--to needs a pipeline: `fs pipeline <client>/<pipeline> --to <stage>`."
)
FLAG_NEEDS_TO = "--note, --item and --plan go with --to."
LONG_NOTE = "--note holds {limit} characters at most."
NOT_READ = "{client}: the {what} could not be read ({call})."
NO_PIPELINE = "{client} has no pipeline named {name!r} on a linked workspace."
TWO_PIPELINES = (
    "{name!r} names more than one pipeline of {client} — rename one in Fabric."
)
NO_STAGE = "the pipeline {pipeline} has no stage {stage!r}."
TWO_STAGES = (
    "{stage!r} names more than one stage of the pipeline {pipeline}: "
    "{names} — type the exact stage name."
)
FIRST = (
    "{stage} is the first stage of the pipeline: no stage deploys to it — "
    "nothing was sent."
)
UNLINKED_STAGE = (
    "the stage {stage} is on a workspace {client} does not link — "
    "`fs clients link` links it. Nothing was sent."
)
HEAD = "pipelines · {client} · {count}"
NONE = "no pipeline has a stage on a linked workspace of {client}."
PIPELINE_ROW = "{name}"
STAGE_ROW = "  {order} {stage} · {workspace} · {where}"
LINKED = "linked · {mark} · writes {writes}"
NOT_LINKED = "not linked"
NO_WORKSPACE = "no workspace"

ToOption = Annotated[
    str | None,
    typer.Option(
        "--to",
        help="Deploy to this stage, by name or order number. The stage before "
        "it is the source.",
        show_default=False,
    ),
]
NoteOption = Annotated[
    str | None,
    typer.Option("--note", help="A note the tenant keeps with the deploy."),
]
ItemOption = Annotated[
    list[str] | None,
    typer.Option(
        "--item",
        help="Deploy only this item of the source stage, by name. Repeat it.",
    ),
]


class Stop(Exception):
    """Exit 2 before the gate, with what `unanswered` names."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _stop(exc: Stop) -> typer.Exit:
    unanswered(exc.reason, exc.message)
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(exc.message)}")
    return typer.Exit(EXIT_ERROR)


@dataclass(frozen=True)
class Stage:
    """One stage of a pipeline, as fs shows it."""

    stage_id: str
    order: int
    name: str
    workspace_id: str
    workspace_name: str
    linked: str

    def row(self, profile: Profile) -> dict[str, Any]:
        linked = bool(self.linked)
        return {
            "id": self.stage_id,
            "order": self.order,
            "name": self.name,
            "workspace_id": self.workspace_id or None,
            "workspace": self.linked or self.workspace_name or None,
            "linked": linked,
            "mark": profile.stage_of(self.linked) if linked else None,
            "writes": profile.writes_on(self.linked) if linked else None,
        }


@dataclass(frozen=True)
class Pipeline:
    pipeline_id: str
    name: str
    stages: tuple[Stage, ...]


def parse_scope(context: Any, scope: str | None) -> tuple[Profile, str | None]:
    """The client, and the pipeline name or `None`."""
    if scope is None:
        if context.profile is None:
            raise Stop(UNANSWERED_SCOPE, NO_CLIENT)
        return context.profile, None
    parts = [part.strip() for part in scope.split("/", 1)]
    if not all(parts):
        raise Stop(UNANSWERED_SCOPE, BAD_SCOPE.format(scope=scope))
    try:
        profile = context.store.get(parts[0])
    except ProfileError as exc:
        raise Stop(UNANSWERED_PROFILE, str(exc)) from None
    return profile, (parts[1] if len(parts) == 2 else None)


def _stages(profile: Profile, rows: Sequence[Mapping[str, Any]]) -> tuple[Stage, ...]:
    linked = {i.lower(): name for name, i in profile.workspace_map.items()}
    stages = []
    for row in stage_deploy.ordered(rows):
        workspace_id = str(row.get("workspaceId") or "")
        try:
            order = int(row.get("order"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            order = 0
        stages.append(
            Stage(
                stage_id=str(row.get("id") or ""),
                order=order,
                name=stage_deploy.clean(row.get("displayName")),
                workspace_id=workspace_id,
                workspace_name=stage_deploy.clean(row.get("workspaceName")),
                linked=linked.get(workspace_id.lower(), "") if workspace_id else "",
            )
        )
    return tuple(stages)


def read_pipelines(profile: Profile, name: str | None) -> list[Pipeline]:
    """The pipelines with a stage on a linked workspace of `profile`, or the
    ones named `name`. One read for the list, one for each pipeline's stages."""
    with estate.open_client(profile, fresh=True) as client:
        try:
            listed = client.deployment_pipelines().rows
        except RestError as exc:
            raise Stop(
                UNANSWERED_READ,
                NOT_READ.format(
                    client=profile.name,
                    what="pipeline list",
                    call=call_of(str(exc)) or type(exc).__name__,
                ),
            ) from None
        if name is not None:
            listed = tuple(
                row
                for row in listed
                if str(row.get("displayName") or "").casefold() == name.casefold()
            )
        found = []
        for row in listed:
            pipeline_id = str(row.get("id") or "")
            try:
                stages = client.pipeline_stages(pipeline_id).rows
            except RestError as exc:
                raise Stop(
                    UNANSWERED_READ,
                    NOT_READ.format(
                        client=profile.name,
                        what="stage list",
                        call=call_of(str(exc)) or type(exc).__name__,
                    ),
                ) from None
            shown = _stages(profile, stages)
            if any(stage.linked for stage in shown):
                found.append(
                    Pipeline(
                        pipeline_id, stage_deploy.clean(row.get("displayName")), shown
                    )
                )
    return sorted(found, key=lambda p: p.name.casefold())


def one_pipeline(profile: Profile, name: str) -> Pipeline:
    found = read_pipelines(profile, name)
    if not found:
        raise Stop(
            UNANSWERED_PIPELINE, NO_PIPELINE.format(client=profile.name, name=name)
        )
    if len(found) > 1:
        raise Stop(
            UNANSWERED_AMBIGUOUS, TWO_PIPELINES.format(client=profile.name, name=name)
        )
    return found[0]


def pick_stage(pipeline: Pipeline, to: str) -> Stage:
    """The stage `--to` names: its name, or its order number.

    A stage whose name is exactly `to` wins, a name of digits included. Else
    the stages whose name matches without case or as the same number (`02`
    and `2`), and the stage whose order is `to`, must be one stage: two
    different stages are ambiguous."""
    wanted = to.strip()
    number = int(wanted) if wanted.isdigit() else None
    exact = [stage for stage in pipeline.stages if stage.name == wanted]
    if not exact:
        exact = [
            stage
            for stage in pipeline.stages
            if stage.name.casefold() == wanted.casefold()
            or (number is not None and stage.order == number)
            or (
                number is not None
                and stage.name.isdigit()
                and int(stage.name) == number
            )
        ]
    if not exact:
        raise Stop(
            UNANSWERED_STAGE, NO_STAGE.format(pipeline=pipeline.name, stage=wanted)
        )
    if len(exact) > 1:
        raise Stop(
            UNANSWERED_AMBIGUOUS,
            TWO_STAGES.format(
                stage=wanted,
                pipeline=pipeline.name,
                names=", ".join(f"{s.order} {s.name}" for s in exact),
            ),
        )
    return exact[0]


def source_stage(pipeline: Pipeline, stage: Stage) -> Stage:
    """The stage just before `stage`: the source of its deploy."""
    before = [s for s in pipeline.stages if s.order == stage.order - 1]
    if len(before) != 1:
        raise Stop(UNANSWERED_STAGE, FIRST.format(stage=stage.name))
    return before[0]


def _show(profile: Profile, pipelines: Sequence[Pipeline], *, json_mode: bool) -> None:
    if json_mode:
        emit_json(
            {
                "profile": profile.name,
                "count": len(pipelines),
                "pipelines": [
                    {
                        "id": one.pipeline_id,
                        "name": one.name,
                        "stages": [stage.row(profile) for stage in one.stages],
                    }
                    for one in pipelines
                ],
            }
        )
        return
    out = console()
    out.print(safe_text(HEAD.format(client=profile.name, count=len(pipelines))))
    if not pipelines:
        out.print(safe_text(NONE.format(client=profile.name)))
    for one in pipelines:
        out.print(safe_text(PIPELINE_ROW.format(name=one.name)))
        for stage in one.stages:
            row = stage.row(profile)
            if stage.linked:
                where = LINKED.format(
                    mark=row["mark"], writes="on" if row["writes"] else "off"
                )
            else:
                where = NOT_LINKED if stage.workspace_id else NO_WORKSPACE
            out.print(
                safe_text(
                    STAGE_ROW.format(
                        order=stage.order,
                        stage=stage.name,
                        workspace=row["workspace"] or "—",
                        where=where,
                    )
                )
            )


def pipeline(
    ctx: typer.Context,
    scope: Annotated[
        str | None,
        typer.Argument(
            help="client, or client/pipeline. With no scope: the active client.",
            show_default=False,
        ),
    ] = None,
    to: ToOption = None,
    note: NoteOption = None,
    item: ItemOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """List the stages of each pipeline of a client, or push one stage on.

    The pipelines are Fabric deployment pipelines. `--to <stage>` deploys the
    stage before it to it, through the write gate."""
    # TODO(#218): the first line says "deployment pipeline" once #218 lifts
    # the rule of `test_docs` that keeps "deploy" out of the root help.
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    items = tuple(name.strip() for name in item or () if name.strip())
    try:
        profile, name = parse_scope(context, scope)
        if to is None and (note is not None or items or plan):
            raise Stop(UNANSWERED_SCOPE, FLAG_NEEDS_TO)
        if to is not None and name is None:
            raise Stop(UNANSWERED_SCOPE, TO_NEEDS_PIPELINE)
        if note is not None and len(note) > stage_deploy.NOTE_MAX:
            raise Stop(UNANSWERED_SCOPE, LONG_NOTE.format(limit=stage_deploy.NOTE_MAX))
    except Stop as exc:
        raise _stop(exc) from None
    if to is None:
        try:
            shown = [one_pipeline(profile, name)] if name else read_pipelines(
                profile, None
            )
        except Stop as exc:
            raise _stop(exc) from None
        _show(profile, shown, json_mode=context.json_mode)
        raise typer.Exit(EXIT_CLEAN)
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        found = one_pipeline(profile, name or "")
        stage = pick_stage(found, to)
        if not stage.linked:
            raise Stop(
                gate.REFUSED_WORKSPACE,
                UNLINKED_STAGE.format(stage=stage.name, client=profile.name),
            )
        source = source_stage(found, stage)
    except Stop as exc:
        raise _stop(exc) from None
    code = cli_gate.run_write(
        stage_deploy.StageDeploy(
            pipeline_id=found.pipeline_id,
            pipeline=found.name,
            source_stage_id=source.stage_id,
            target_stage_id=stage.stage_id,
            target_stage=stage.name,
            note=note or "",
            items=items,
        ),
        gate.Target(profile, stage.linked),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    raise typer.Exit(code)
