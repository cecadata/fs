"""`fs git status|commit|update <client>/<workspace>` (#152): a workspace and
its Git branch. No screen.

- `fs git status` is a read: the connection, both heads and the changed
  items. Exit 0 in sync, 1 when an item or a head differs.
- `fs git commit` and `fs git update` are writes: one call of
  `cli/gate.run_write` each, with a write type of `core/writes/git.py`. The
  write opt-in and the `read_only` flag run first, inside the gate, before the
  Git reads of the plan.
- The workspace is a linked name (or its id). fs never connects or
  initializes a workspace, and never sets up Git credentials: a workspace
  that is not connected exits 2 and names the portal.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import lookup
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_FINDINGS, AppContext, app_context
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.cli.tokens import GLYPH_FAIL, GLYPH_PASS, GLYPH_WARN
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.core.writes import git as git_write
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: Every line a person sees from these commands, besides the gate's and the
#: write type's.
BAD_SCOPE = "invalid scope {scope!r}: expected <client>/<workspace>."
NOT_READ = "{where}: the Git {what} could not be read ({call})."
HEAD = "git · {where} · {provider} · {repository} · branch {branch}"
FOLDER = "  folder: {directory}"
HEADS = "  workspace head {workspace} · remote head {remote}"
IN_SYNC = GLYPH_PASS + " in sync with Git"
ROW = "{glyph} {state} · {label}{sides}"
SIDES = " · {sides}"
SIDE_WORKSPACE = "{change} in the workspace"
SIDE_REMOTE = "{change} in Git"
HEAD_NONE = "git · {where} · {connection}"

#: `connection` of `fs git status` (#87): the words of the Git connection.
CONNECTED = "connected"
NOT_CONNECTED = "not connected"
NOT_INITIALIZED = "not initialized"

#: What `unanswered` names when the Git status is not ready.
UNANSWERED_BUSY = git_write.REFUSED_BUSY

git_app = typer.Typer(
    name="git",
    help="A workspace and its Git branch: the status, a commit, an update.",
    no_args_is_help=False,
)

ScopeArgument = Annotated[
    str,
    typer.Argument(
        help="client/workspace — e.g. acme/dev. The workspace is a linked name.",
        show_default=False,
    ),
]
MessageOption = Annotated[
    str | None,
    typer.Option(
        "--message",
        help="The commit message, 300 characters at most. Without it the Git "
        "provider's default.",
    ),
]
ItemOption = Annotated[
    list[str] | None,
    typer.Option(
        "--item",
        help="Commit only this changed item, by name. Give it more than once "
        "for more items. Without it every item with a workspace change.",
    ),
]
OverrideOption = Annotated[
    bool,
    typer.Option(
        "--allow-override",
        help="Items in conflict take the Git side (the policy PreferRemote): "
        "the workspace side of each is lost.",
    ),
]
KeepOption = Annotated[
    bool,
    typer.Option(
        "--keep-workspace",
        help="Items in conflict keep the workspace side (the policy "
        "PreferWorkspace): Git's change to each is not taken. Not with "
        "--allow-override.",
    ),
]


def parse(context: AppContext, scope: str) -> tuple[Profile, str]:
    """The client and the linked name of `client/workspace`."""
    parts = [part.strip() for part in scope.split("/")]
    if len(parts) != 2 or not all(parts):
        raise lookup.NotFound(
            lookup.UNANSWERED_SCOPE, BAD_SCOPE.format(scope=scope)
        )
    client, workspace = parts
    try:
        profile = context.store.get(client)
    except ProfileError as exc:
        raise lookup.NotFound(lookup.UNANSWERED_PROFILE, str(exc)) from None
    for name, workspace_id in profile.workspace_map.items():
        if workspace in (name, workspace_id):
            return profile, name
    raise lookup.NotFound(
        lookup.UNANSWERED_WORKSPACE,
        lookup.NO_WORKSPACE.format(client=profile.name, workspace=workspace),
    )


def _scope(ctx: typer.Context, scope: str) -> tuple[AppContext, Profile, str]:
    context = app_context(ctx)
    try:
        profile, workspace = parse(context, scope)
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    return context, profile, workspace


def _write(
    ctx: typer.Context,
    scope: str,
    write: gate.WriteType,
    plan_hash: Any,
    plan: bool = False,
) -> None:
    cli_gate.plan_flags(plan, plan_hash)
    context, profile, workspace = _scope(ctx, scope)
    code = cli_gate.run_write(
        write,
        gate.Target(profile, workspace),
        json_mode=context.json_mode,
        plan_hash=plan_hash,
        plan_only=plan,
    )
    raise typer.Exit(code)


# -- the read -----------------------------------------------------------------


class NoGit(Exception):
    """The workspace answered, and it has no Git to compare (#87): not
    connected, not initialized, or a status with no head. A finding of
    `fs git status` (exit 1), never a read that failed."""

    def __init__(self, link: git_write.GitLink, connection: str, note: str) -> None:
        super().__init__(note)
        self.link = link
        self.connection = connection
        self.note = note


def _connection_word(link: git_write.GitLink) -> str:
    if link.state == git_write.CONNECTED:
        return CONNECTED
    if link.state == git_write.NOT_CONNECTED or not link.repository:
        return NOT_CONNECTED
    return NOT_INITIALIZED


def _read(
    profile: Profile, workspace: str
) -> tuple[git_write.GitLink, git_write.GitStatus]:
    """One fresh read of the connection, then of the status. A workspace
    with no Git to compare is `NoGit`."""
    where = f"{profile.name}/{workspace}"
    workspace_id = profile.workspace_map[workspace]
    what = "connection"
    try:
        with estate.open_client(profile, fresh=True) as client:
            link = git_write.link_of(
                client.read_path(git_write.connection_path(workspace_id))
            )
            refusal = git_write.link_refusal(link, where)
            if refusal:
                raise NoGit(link, _connection_word(link), refusal)
            what = "status"
            payload = client.read_path(git_write.status_path(workspace_id))
    except RestError as exc:
        if what == "status" and exc.status_code == git_write.ACCEPTED:
            raise lookup.NotFound(
                UNANSWERED_BUSY, git_write.BUSY.format(where=where, sent="")
            ) from None
        call = call_of(str(exc)) or type(exc).__name__
        message = NOT_READ.format(where=where, what=what, call=call)
        raise lookup.NotFound(lookup.UNANSWERED_READ, message) from None
    state = git_write.status_of(payload)
    if not (state.workspace_head and state.remote_commit):
        raise NoGit(link, CONNECTED, git_write.NO_HEAD.format(where=where, sent=""))
    return link, state


def _no_git(
    context: AppContext, profile: Profile, workspace: str, none: NoGit
) -> None:
    """The answer of a workspace with no Git to compare: the keys of the
    status, no heads, no change, and the sentence that names the portal."""
    link = none.link
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": workspace,
                "workspace_id": profile.workspace_map[workspace],
                "connection": none.connection,
                "note": none.note,
                "provider": link.provider or None,
                "repository": link.repository or None,
                "branch": link.branch or None,
                "directory": link.directory or None,
                "workspace_head": None,
                "remote_commit": None,
                "in_sync": False,
                "count": 0,
                "changes": [],
            }
        )
        return
    out = console()
    where = f"{profile.name}/{workspace}"
    out.print(safe_text(HEAD_NONE.format(where=where, connection=none.connection)))
    out.print(safe_text(f"{GLYPH_WARN} {none.note}"))


def _sides(change: git_write.GitChange) -> str:
    sides = []
    if change.workspace_change:
        sides.append(SIDE_WORKSPACE.format(change=change.workspace_change))
    if change.remote_change:
        sides.append(SIDE_REMOTE.format(change=change.remote_change))
    return SIDES.format(sides=", ".join(sides)) if sides else ""


@git_app.command("status")
def status(ctx: typer.Context, scope: ScopeArgument) -> None:
    """The Git connection of a workspace and what differs from its branch. A
    read: exit 0 in sync, 1 when an item or a head differs."""
    context, profile, workspace = _scope(ctx, scope)
    where = f"{profile.name}/{workspace}"
    try:
        link, state = _read(profile, workspace)
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    except NoGit as none:
        # An answer, and a finding (#87): exit 1, never 2.
        _no_git(context, profile, workspace, none)
        raise typer.Exit(EXIT_FINDINGS) from None
    code = EXIT_CLEAN if state.in_sync else EXIT_FINDINGS
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": workspace,
                "workspace_id": profile.workspace_map[workspace],
                "connection": CONNECTED,
                "note": None,
                "provider": link.provider,
                "repository": link.repository,
                "branch": link.branch,
                "directory": link.directory,
                "workspace_head": state.workspace_head,
                "remote_commit": state.remote_commit,
                "in_sync": state.in_sync,
                "count": len(state.changes),
                "changes": [
                    {
                        "name": change.name,
                        "type": change.item_type,
                        "item_id": change.key,
                        "state": change.state,
                        "workspace_change": change.workspace_change,
                        "remote_change": change.remote_change,
                    }
                    for change in state.changes
                ],
            }
        )
        raise typer.Exit(code)
    out = console()
    lines = [
        HEAD.format(
            where=where,
            provider=link.provider,
            repository=link.repository,
            branch=link.branch,
        )
    ]
    if link.directory:
        lines.append(FOLDER.format(directory=link.directory))
    lines.append(
        HEADS.format(
            workspace=git_write.short(state.workspace_head),
            remote=git_write.short(state.remote_commit),
        )
    )
    if state.in_sync:
        lines.append(IN_SYNC)
    for change in state.changes:
        glyph = GLYPH_FAIL if change.in_conflict else GLYPH_WARN
        lines.append(
            ROW.format(
                glyph=glyph,
                state=change.state,
                label=change.label,
                sides=_sides(change),
            )
        )
    for line in lines:
        out.print(safe_text(line))
    raise typer.Exit(code)


# -- the writes ---------------------------------------------------------------


@git_app.command("commit")
def commit(
    ctx: typer.Context,
    scope: ScopeArgument,
    message: MessageOption = None,
    item: ItemOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Commit the workspace changes to the Git branch, through the write gate."""
    write = git_write.GitCommit(message=message or "", items=tuple(item or ()))
    _write(ctx, scope, write, plan_hash, plan)


@git_app.command("update")
def update(
    ctx: typer.Context,
    scope: ScopeArgument,
    allow_override: OverrideOption = False,
    keep_workspace: KeepOption = False,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Update the workspace from the head of its Git branch, through the write
    gate."""
    write = git_write.GitUpdate(
        allow_override=allow_override, keep_workspace=keep_workspace
    )
    _write(ctx, scope, write, plan_hash, plan)
