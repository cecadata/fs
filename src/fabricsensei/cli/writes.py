"""The first write commands (#76, #147), and the refresh history read.

- `fs refresh run <client>/<model> [--wait]`: refresh a model now.
- `fs refresh history <client>/<model>`: its refresh runs. A read: no gate.
- `fs run <client>/<item> [--wait]`: run a notebook, a pipeline, a Dataflow
  Gen2, a Spark job definition or a copy job now.
- `fs cancel <client>/<name>`: cancel the running refresh of a model, or the
  running run of a run item.

Each write is one call of `cli/gate.run_write` with a write type of
`core/writes/`: the opt-in, the flag, the switch, the plan, the confirm,
the second plan, the send, the verify and the journal are the gate's. This
module only finds the target.

**The scope** is the one of `fs blip`: `client/name`. The name is matched in
every linked workspace of the client, without case. A name in two workspaces
exits 2 and names them: `--workspace <linked name>` picks one.

**No read before the opt-in.** A write command checks the write opt-in and the
`read_only` flag (`gate.check_tenant`) before it reads the item lists to find
its target. A refused client is not read at all.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_FINDINGS, app_context
from fabricsensei.cli.lookup import (
    UNANSWERED_REFRESH,
    Found,
    NotFound,
    ScopeArgument,
    TypeOption,
    WorkspaceOption,
    _stop,
    find,
    hint_scope,
    is_model,
    parse,
)
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_RUNNING,
    GLYPH_WARN,
)
from fabricsensei.core import gate, runs
from fabricsensei.core.redact import redact_payload
from fabricsensei.core.refresh import (
    STATE_FAILED,
    STATE_NO_RUNS,
    STATE_OK,
    STATE_RUNNING,
    RefreshRun,
)
from fabricsensei.core.writes.cancel import CancelRefresh, CancelRun
from fabricsensei.core.writes.refresh import RefreshModel
from fabricsensei.core.writes.run import RunItem
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import call_of

#: Every line a person sees from these commands, besides the gate's and the
#: lookup's (`cli/lookup.py`).
HISTORY_NOT_READ = "{scope}: the refresh history could not be read ({call})."
HISTORY_HEAD = "refresh history · {client}/{workspace}/{model} · {count} run(s)"
HISTORY_ROW = "{glyph} {start} · {status} · {took} · {kind}"
HISTORY_NONE = GLYPH_OFF + " never refreshed"

_GLYPHS = {
    STATE_OK: GLYPH_PASS,
    STATE_FAILED: GLYPH_FAIL,
    STATE_RUNNING: GLYPH_RUNNING,
}

refresh_app = typer.Typer(
    name="refresh",
    help="Refresh a model now, or read its refresh history.",
    no_args_is_help=False,
)

WaitOption = Annotated[
    bool,
    typer.Option(
        "--wait",
        help="Wait for a run that is going to end first, then wait for the new "
        "one to end.",
    ),
]
def _write(
    ctx: typer.Context,
    scope: str,
    *,
    workspace: str | None,
    plan_hash: str | None,
    wanted: Any,
    noun: str,
    command: str,
    build: Any,
    kind: str | None = None,
    plan_reads: int = 0,
    plan: bool = False,
) -> None:
    """Find the target, then hand the write to the gate. `plan_reads` is
    the reads the write's plan spends, for the budget check of `find`.
    `plan` (`--plan`) stops the gate after the plan: nothing is sent."""
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    try:
        profile, name = parse(context, scope, noun=noun, command=command)
    except NotFound as exc:
        raise _stop(exc) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    try:
        # A write: the budget is checked before the item lists (#155).
        target = find(
            profile, name, workspace=workspace, wanted=wanted, noun=noun, kind=kind,
            plan_reads=plan_reads,
        )  # fmt: skip
    except NotFound as exc:
        raise _stop(exc) from None
    code = cli_gate.run_write(
        build(target, hint_scope(scope, workspace, kind)),
        gate.Target(profile, target.workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    raise typer.Exit(code)


@refresh_app.command("run")
def refresh_run(
    ctx: typer.Context,
    scope: ScopeArgument,
    wait: WaitOption = False,
    workspace: WorkspaceOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Refresh a model now, through the write gate."""
    _write(
        ctx,
        scope,
        workspace=workspace,
        plan_hash=plan_hash,
        plan=plan,
        wanted=is_model,
        noun="model",
        command="fs refresh run",
        build=lambda found, typed: RefreshModel(
            dataset_id=found.item_id, model=found.name, scope=typed, wait=wait
        ),
    )


def run_now(
    ctx: typer.Context,
    scope: ScopeArgument,
    wait: WaitOption = False,
    workspace: WorkspaceOption = None,
    kind: TypeOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Run a notebook, pipeline, dataflow, Spark job or copy job now."""
    _write(
        ctx,
        scope,
        workspace=workspace,
        kind=kind,
        plan_hash=plan_hash,
        plan=plan,
        wanted=runs.is_run_item,
        noun="run item",
        command="fs run",
        build=lambda found, typed: RunItem(
            item_id=found.item_id,
            item=found.name,
            item_type=found.item_type,
            scope=typed,
            wait=wait,
        ),
    )


def _cancel_of(found: Found, typed: str) -> gate.WriteType:
    if is_model(found.item_type):
        return CancelRefresh(dataset_id=found.item_id, model=found.name)
    return CancelRun(item_id=found.item_id, item=found.name, item_type=found.item_type)


def cancel(
    ctx: typer.Context,
    scope: ScopeArgument,
    workspace: WorkspaceOption = None,
    kind: TypeOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Cancel the running refresh of a model, or the running run of an item."""
    _write(
        ctx,
        scope,
        workspace=workspace,
        kind=kind,
        plan_hash=plan_hash,
        plan=plan,
        wanted=lambda kind: is_model(kind) or runs.is_run_item(kind),
        noun="model or run item",
        command="fs cancel",
        build=_cancel_of,
    )


# -- the refresh history: a read ---------------------------------------------


def _took(run: RefreshRun) -> str:
    seconds = run.duration_seconds
    if seconds is None:
        return "—"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{rest}s"


def _start(run: RefreshRun) -> str:
    if run.start_utc is None:
        return "no start time"
    return run.start_utc.strftime("%Y-%m-%d %H:%M UTC")


@refresh_app.command("history")
def refresh_history(
    ctx: typer.Context,
    scope: ScopeArgument,
    workspace: WorkspaceOption = None,
) -> None:
    """The refresh runs of one model, newest first. A read: no write."""
    context = app_context(ctx)
    try:
        profile, name = parse(
            context, scope, noun="model", command="fs refresh history"
        )
        found = find(
            profile, name, workspace=workspace, wanted=is_model, noun="model",
            plan_reads=None,
        )  # fmt: skip
    except NotFound as exc:
        raise _stop(exc) from None
    listing = estate.list_refreshes(
        profile, found.workspace_id, found.item_id, fresh=True, model=found.name
    )
    if listing.status != estate.REFRESH_READ:
        message = HISTORY_NOT_READ.format(
            scope=f"{profile.name}/{found.name}",
            call=call_of(listing.detail) or "failed",
        )
        raise _stop(NotFound(UNANSWERED_REFRESH, message))
    state = listing.runs[0].state if listing.runs else STATE_NO_RUNS
    code = EXIT_FINDINGS if state == STATE_FAILED else EXIT_CLEAN
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": found.workspace,
                "workspace_id": found.workspace_id,
                "model": found.name,
                "item_id": found.item_id,
                "state": state,
                "count": len(listing.runs),
                # The tenant's error text can hold a secret, a URL or a host:
                # cut as every failure payload is (`core.redact`).
                "runs": [
                    {**run.to_dict(), "error": redact_payload(run.error)}
                    for run in listing.runs
                ],
            }
        )
        raise typer.Exit(code)
    out = console()
    out.print(
        safe_text(
            HISTORY_HEAD.format(
                client=profile.name,
                workspace=found.workspace,
                model=found.name,
                count=len(listing.runs),
            )
        )
    )
    if not listing.runs:
        out.print(HISTORY_NONE)
    for run in listing.runs:
        out.print(
            safe_text(
                HISTORY_ROW.format(
                    glyph=_GLYPHS.get(run.state, GLYPH_WARN),
                    start=_start(run),
                    status=run.status or run.state,
                    took=_took(run),
                    kind=run.refresh_type or "—",
                )
            )
        )
    raise typer.Exit(code)
