"""`fs params <client>/<model>` (#150): read the parameters of a model, or
change them with `--set name=value`, through the write gate.

- Without `--set` it is a read: one item list read for each linked
  workspace, and one parameter read. Exit 0, or 2 when the scope names no
  one model or the parameters could not be read.
- With `--set` it is a write: `core/writes/params.SetParameters` through
  `cli/gate.run_write`. The scope, `--workspace` and the order of the checks
  are the ones of `fs refresh run` (`cli/writes.py`); the search is
  `cli/lookup.py`'s.

A value can be a server name or a connection string: it prints as the tenant
holds it, with every secret cut (`core.writes.params.shown`).
"""

from __future__ import annotations

from typing import Annotated

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import lookup
from fabricsensei.cli import writes as cli_writes
from fabricsensei.cli.context import EXIT_CLEAN, app_context
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.core import gate
from fabricsensei.core.writes import params
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of, status_hint

#: The statuses of a failed read that say what to do, not what the model is.
STATUS_HINTED = frozenset({401, 403, 429})

#: What `unanswered` names for a bad `--set`.
UNANSWERED_SET = "set"

#: Every line a person sees from the read.
HEAD = "parameters · {client}/{workspace}/{model} · {count}"
ROW = "  {name} · {kind} · {value}"
NONE = "  no parameters"
HASH_WITHOUT_SET = "--plan-hash goes with --set: a read needs no confirm."
PLAN_WITHOUT_SET = "--plan goes with --set: a read has no plan."

SetOption = Annotated[
    list[str] | None,
    typer.Option(
        "--set",
        help="name=value: change one parameter, through the write gate. "
        "Repeat it for more. Names are case-sensitive.",
        show_default=False,
    ),
]


def params_command(
    ctx: typer.Context,
    scope: lookup.ScopeArgument,
    settings: SetOption = None,
    workspace: lookup.WorkspaceOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Read the parameters of a model, or change them with --set name=value.

    A change goes through the write gate. The new values apply after the next
    refresh: `fs refresh run` starts one.
    """
    cli_gate.plan_flags(plan, plan_hash)
    if not settings:
        if plan_hash is not None:
            raise lookup._stop(lookup.NotFound(UNANSWERED_SET, HASH_WITHOUT_SET))
        if plan:
            raise lookup._stop(lookup.NotFound(UNANSWERED_SET, PLAN_WITHOUT_SET))
        _read(ctx, scope, workspace)
        return
    # The order of AGENTS.md: the scope, the client and the tenant are
    # checked before a `--set` is read.
    try:
        profile, _ = lookup.parse(
            app_context(ctx), scope, noun="model", command="fs params"
        )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        parsed = params.parse_settings(settings)
    except ValueError as exc:
        raise lookup._stop(lookup.NotFound(UNANSWERED_SET, f"{exc}.")) from None
    cli_writes._write(
        ctx,
        scope,
        workspace=workspace,
        plan_hash=plan_hash,
        plan=plan,
        wanted=lookup.is_model,
        noun="model",
        command="fs params",
        build=lambda found, typed: params.SetParameters(
            dataset_id=found.item_id, model=found.name, scope=typed, settings=parsed
        ),
        # A write: the budget is checked for the plan's read first (#223).
        plan_reads=params.PLAN_READS,
    )


def _read(ctx: typer.Context, scope: str, workspace: str | None) -> None:
    context = app_context(ctx)
    try:
        profile, name = lookup.parse(
            context, scope, noun="model", command="fs params"
        )
        found = lookup.find(
            profile, name, workspace=workspace, wanted=lookup.is_model, noun="model"
        )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    try:
        with estate.open_client(profile, fresh=True) as client:
            payload = client.dataset_parameters(found.workspace_id, found.item_id)
        parameters = params.parse_parameters(payload)
    except (RestError, ValueError) as exc:
        why = (
            call_of(str(exc)) or type(exc).__name__
            if isinstance(exc, RestError)
            else str(exc)
        )
        # A sign-in, a permission or a throttle is no fact about the model:
        # it gets the status hint, never the DirectQuery one (dogfood gap 10).
        status = exc.status_code if isinstance(exc, RestError) else None
        hint = (
            status_hint(status, profile.name)
            if status in STATUS_HINTED
            else params.UNSUPPORTED
        )
        message = params.NOT_READ.format(model=found.name, why=why, unsupported=hint)
        raise lookup._stop(
            lookup.NotFound(params.REFUSED_READ, f"{message}.")
        ) from None
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": found.workspace,
                "workspace_id": found.workspace_id,
                "model": found.name,
                "item_id": found.item_id,
                "count": len(parameters),
                "parameters": [one.to_dict() for one in parameters],
            }
        )
        raise typer.Exit(EXIT_CLEAN)
    out = console()
    out.print(
        safe_text(
            HEAD.format(
                client=profile.name,
                workspace=found.workspace,
                model=found.name,
                count=len(parameters),
            )
        )
    )
    if not parameters:
        out.print(NONE)
    for one in parameters:
        out.print(
            safe_text(
                ROW.format(
                    name=one.name, kind=one.kind.lower() or "—", value=one.shown()
                )
            )
        )
    raise typer.Exit(EXIT_CLEAN)
