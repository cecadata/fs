"""`fs takeover <client>/<model>` (#155): make the client account the owner
of a model, through the write gate (`cli/gate.py`). No screen.

- The name is found as `fs cancel` finds one (`cli/lookup.py`): a model or a
  run item, in every linked workspace of the client, without case,
  `--workspace` and `--type` to pick one. A run item is found, then refused
  with one plain line: only a model has an owner to take over (exit 2,
  `item`). Nothing is read for it.
- The gate's checks of the tenant and the `read_only` flag run before the
  item lists are read, so a refused tenant is not read at all. The budget is
  checked before them too, with the plan reads counted.
- After a write that ran, or a model the client account owns already, the
  command prints the next step on stderr: enter the data source credentials
  in the service. fs does not enter them.
"""

from __future__ import annotations

from typing import Annotated

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import lookup
from fabricsensei.cli.context import EXIT_CLEAN, app_context
from fabricsensei.cli.render import console, safe_text
from fabricsensei.core import gate, runs
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes import takeover as takeover_write

#: Every line a person sees from this command, besides the gate's and the
#: search's (`cli/lookup.py`).
MODELS_ONLY = (
    "{name} is a {word}: only a model has an owner to take over — "
    "nothing was sent."
)
NEXT_STEP = (
    "next: enter the data source credentials of {model} as the new owner — "
    "the Power BI service: the model's settings, then Data source credentials"
)


def takeover(
    ctx: typer.Context,
    scope: Annotated[
        str,
        typer.Argument(
            help="client/model — e.g. acme/Sales. The name is matched in every "
            "linked workspace.",
            show_default=False,
        ),
    ],
    workspace: lookup.WorkspaceOption = None,
    kind: lookup.TypeOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Take over a model: the client account becomes its owner."""
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    try:
        profile, name = lookup.parse(
            context, scope, noun="model", command="fs takeover"
        )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        found = lookup.find(
            profile,
            name,
            workspace=workspace,
            wanted=lambda t: lookup.is_model(t) or runs.is_run_item(t),
            noun="model",
            kind=kind,
            plan_reads=takeover_write.PLAN_READS,
        )
        if not lookup.is_model(found.item_type):
            raise lookup.NotFound(
                lookup.UNANSWERED_ITEM,
                MODELS_ONLY.format(
                    name=found.name, word=runs.type_word(found.item_type)
                ),
            )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    code = cli_gate.run_write(
        takeover_write.TakeOver(dataset_id=found.item_id, model=found.name),
        gate.Target(profile, found.workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    if code == EXIT_CLEAN and not plan:
        line = NEXT_STEP.format(model=redact_text(found.name))
        console(stderr=True).print(safe_text(line))
    raise typer.Exit(code)
