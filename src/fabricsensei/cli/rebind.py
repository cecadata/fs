"""`fs rebind <client>/<report> --to <client>[/<workspace>]/<model>` (#151):
point a report at another model, through the write gate (`cli/gate.py`). No
screen.

- The report is found as `fs run` finds an item: by name, in every linked
  workspace of the client, without case. `--workspace` picks the report's
  workspace when the name is in more than one. That workspace is the gate's
  target: the write lands there, and needs its writes on. A paginated report
  is found too, and the plan refuses it (`report`).
- The model is found in the client's model list (`rebind.client_models`):
  every linked workspace of the SAME client, or the one `--to
  <client>/<workspace>/<model>` names. A model of another client is refused
  before any read: a rebind never reaches another tenant. The model's
  workspace is only read.
- The gate's checks of the tenant and the `read_only` flag run before the
  item lists are read, so a refused tenant is not read at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import lookup
from fabricsensei.cli.context import app_context
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile
from fabricsensei.core.writes import rebind as rebind_write
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: Every line a person sees from this command, besides the gate's and the
#: search's (`cli/writes.py`).
BAD_TO = (
    "invalid --to {to!r}: expected <client>/<model> "
    "or <client>/<workspace>/<model>."
)
OTHER_CLIENT = (
    "a report rebinds to a model of its own client only: --to names "
    "{other!r}, the report is in {client!r}."
)
MODEL_AMBIGUOUS = (
    "{name!r} is a model in more than one workspace: {places} — "
    "pass --to {client}/<workspace>/{name}."
)

ToOption = Annotated[
    str,
    typer.Option(
        "--to",
        help="The model: client/model, or client/workspace/model. The client "
        "of the report.",
        show_default=False,
    ),
]


def parse_to(to: str) -> tuple[str, str | None, str]:
    """`(client, workspace or None, model)`. An empty part is an error."""
    parts = [part.strip() for part in to.split("/")]
    if len(parts) not in (2, 3) or not all(parts):
        raise lookup.NotFound(
            lookup.UNANSWERED_SCOPE, BAD_TO.format(to=to)
        )
    if len(parts) == 2:
        return parts[0], None, parts[1]
    return parts[0], parts[1], parts[2]


def find_model(
    profile: Profile, name: str, workspace: str | None
) -> rebind_write.ModelChoice:
    """The one model of the client named `name`, without case. One fresh
    item list read for each workspace looked in."""
    if workspace is not None and not any(
        workspace in pair for pair in profile.workspace_map.items()
    ):
        raise lookup.NotFound(
            lookup.UNANSWERED_WORKSPACE,
            lookup.NO_WORKSPACE.format(client=profile.name, workspace=workspace),
        )
    linked = {i: n for n, i in profile.workspace_map.items()}
    with estate.open_client(profile, fresh=True) as client:

        def items(workspace_id: str) -> Sequence[Mapping[str, Any]]:
            try:
                return client.items(workspace_id).rows
            except RestError as exc:
                raise lookup.NotFound(
                    lookup.UNANSWERED_READ,
                    lookup.NOT_READ.format(
                        client=profile.name,
                        workspace=linked.get(workspace_id, workspace_id),
                        call=call_of(str(exc)) or type(exc).__name__,
                    ),
                ) from None

        models = rebind_write.client_models(profile, items, workspace=workspace)
    found = [m for m in models if m.name.casefold() == name.casefold()]
    if not found:
        raise lookup.NotFound(
            lookup.UNANSWERED_ITEM,
            lookup.NOT_FOUND.format(client=profile.name, noun="model", name=name),
        )
    if len(found) > 1:
        raise lookup.NotFound(
            lookup.UNANSWERED_AMBIGUOUS,
            MODEL_AMBIGUOUS.format(
                name=name,
                places=", ".join(m.workspace for m in found),
                client=profile.name,
            ),
        )
    return found[0]


def rebind(
    ctx: typer.Context,
    scope: Annotated[
        str,
        typer.Argument(
            help="client/report — e.g. acme/Sales. The name is matched in every "
            "linked workspace.",
            show_default=False,
        ),
    ],
    to: ToOption,
    workspace: lookup.WorkspaceOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Rebind a report to another model of the same client."""
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    try:
        profile, name = lookup.parse(
            context, scope, noun="report", command="fs rebind"
        )
        client, model_workspace, model_name = parse_to(to)
        if client != profile.name:
            raise lookup.NotFound(
                lookup.UNANSWERED_SCOPE,
                OTHER_CLIENT.format(other=client, client=profile.name),
            )
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        report = lookup.find(
            profile,
            name,
            workspace=workspace,
            wanted=rebind_write.is_report,
            noun="report",
            plan_reads=0,  # a write: the budget is checked first (#155)
        )
        model = find_model(profile, model_name, model_workspace)
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    code = cli_gate.run_write(
        rebind_write.Rebind(
            report_id=report.item_id,
            report=report.name,
            model_id=model.model_id,
            model=model.name,
            model_workspace=model.workspace,
            reads_in=rebind_write.default_reads_in(profile, report.workspace),
            report_type=report.item_type,
        ),
        gate.Target(profile, report.workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    raise typer.Exit(code)
