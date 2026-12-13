"""`fs sql-sync <scope>` (#148): sync a lakehouse SQL endpoint with its
tables, through the write gate (`cli/gate.py`). No screen.

The scope is `client/lakehouse`, or `client/workspace/lakehouse` when the
name is in more than one workspace. A lakehouse name holds no `/`, so the two
forms never mix. With no workspace, `fs` looks for the lakehouse in the
linked workspaces with writes on, after the gate's checks: a refused tenant
or a read-only client reads nothing.
"""

from __future__ import annotations

from typing import Annotated

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.context import EXIT_ERROR, app_context
from fabricsensei.cli.render import UNANSWERED_COMMAND, console, safe_text, unanswered
from fabricsensei.cli.tokens import GLYPH_FAIL
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.core.writes import sql_sync
from fabricsensei.fabric import client as fabric_client

#: Every line a person sees from this command, besides the gate's own.
BAD_SCOPE = (
    "invalid scope {scope!r}: expected <client>/<lakehouse> "
    "or <client>/<workspace>/<lakehouse>"
)
NO_WORKSPACE = "{client} links no workspace."
NO_LAKEHOUSE = (
    "no workspace of {client} with writes on holds a lakehouse named "
    "{name!r} — looked in {looked}."
)
AMBIGUOUS = (
    "{name!r} is a lakehouse in more than one workspace of {client}: "
    "{workspaces} — name one: `fs sql-sync {client}/<workspace>/{name}`."
)
UNREAD = "the lakehouses of {client}/{workspace} could not be read ({reason})."


def _fail(message: str, reason: str = UNANSWERED_COMMAND) -> typer.Exit:
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    unanswered(reason, message)
    return typer.Exit(EXIT_ERROR)


def parse_scope(scope: str) -> tuple[str, str | None, str]:
    """`(client, workspace or None, lakehouse)`. An empty part is an error."""
    parts = [part.strip() for part in scope.split("/")]
    if len(parts) not in (2, 3) or not all(parts):
        raise ValueError(BAD_SCOPE.format(scope=scope))
    if len(parts) == 2:
        return parts[0], None, parts[1]
    return parts[0], parts[1], parts[2]


def find_workspace(profile: Profile, name: str) -> str:
    """The one linked workspace that holds the lakehouse `name`.

    One linked workspace needs no read. Else the gate's checks run first,
    then each workspace with writes on is read. None of them on: the gate's
    refusal for the first workspace."""
    linked = list(profile.workspace_map)
    if not linked:
        raise _fail(NO_WORKSPACE.format(client=profile.name), gate.REFUSED_WORKSPACE)
    if len(linked) == 1:
        return linked[0]
    writable = [workspace for workspace in linked if profile.writes_on(workspace)]
    # A write's reader reads its own workspace only (`cli_gate.read_is_bound`):
    # one connection for each workspace, each closed at the end.
    opened: list[cli_gate.Session] = []
    try:
        return _holder(profile, name, linked, writable, opened)
    finally:
        for session in opened:
            session.close()


def _holder(
    profile: Profile,
    name: str,
    linked: list[str],
    writable: list[str],
    opened: list[cli_gate.Session],
) -> str:
    try:
        cli_gate.connect(gate.Target(profile, (writable or linked)[0]), opened)
    except gate.GateRefused as exc:
        raise _fail(exc.message, exc.reason) from None
    holders = []
    for workspace in writable:
        path = sql_sync.lakehouses_path(profile.workspace_map[workspace])
        try:
            connection = cli_gate.connect(gate.Target(profile, workspace), opened)
            listing = connection.read(path)
        except Exception as exc:  # noqa: BLE001 - an unread list answers nothing
            message = UNREAD.format(
                client=profile.name, workspace=workspace, reason=type(exc).__name__
            )
            raise _fail(message, sql_sync.REFUSED_LAKEHOUSE) from None
        if sql_sync.more_pages(listing):
            where = f"{profile.name}/{workspace}"
            raise _fail(
                sql_sync.LIST_CUT.format(where=where) + ".",
                sql_sync.REFUSED_LAKEHOUSE,
            )
        if sql_sync.matches(listing, name):
            holders.append(workspace)
    if len(holders) == 1:
        return holders[0]
    message = (
        AMBIGUOUS.format(
            name=name, client=profile.name, workspaces=", ".join(holders)
        )
        if holders
        else NO_LAKEHOUSE.format(
            client=profile.name, name=name, looked=", ".join(writable)
        )
    )
    raise _fail(message, sql_sync.REFUSED_LAKEHOUSE)


def sql_sync_command(
    ctx: typer.Context,
    scope: Annotated[
        str,
        typer.Argument(
            help="client/lakehouse, or client/workspace/lakehouse.",
            show_default=False,
        ),
    ],
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Sync a lakehouse SQL endpoint with its tables, and wait for the result.

    It goes through the write gate: the plan, the typed confirm or a plan
    hash, the send, then a wait on the operation. Exit 0 when the operation
    reached Succeeded and no table failed.
    """
    cli_gate.plan_flags(plan, plan_hash)
    context = app_context(ctx)
    try:
        client, workspace, name = parse_scope(scope)
    except ValueError as exc:
        raise _fail(str(exc), "scope") from None
    try:
        profile = context.store.get(client)
    except ProfileError as exc:
        raise _fail(str(exc), "profile") from None
    if workspace is None:
        workspace = find_workspace(profile, name)
    budget = fabric_client.budget_for(profile.name)
    code = cli_gate.run_write(
        sql_sync.SqlSync(name, headroom=budget.remaining),
        gate.Target(profile, workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    raise typer.Exit(code)
