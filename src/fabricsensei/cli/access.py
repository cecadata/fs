"""`fs access <client>/<workspace>` (#156): who can reach a workspace. No
screen.

- With no change flag it is a read: each role assignment, with the principal's
  name, type and role. Exit 0.
- `--add <principal id> --principal-type <type> --role <role>`,
  `--set <principal> --role <role>` and `--remove <principal>` are writes: one
  change per plan, one call of `cli/gate.run_write` with the write type of
  `core/writes/access.py`. The write opt-in, the `read_only` flag and the write
  switch run first, before the role assignment list is read to find the
  principal of a `--set` or a `--remove`.
- A principal is matched in the list by its object id, its user principal
  name or its display name, without case. An add takes an object id and a
  type: `fs` makes no Graph call, so it looks up no name and no email.

**Emails.** The terminal list shows each user's principal name, so a person
sees who. `--json`, the plan, the journal and the activity log never hold one:
they name a principal by its display name (redacted) and its object id.

**The activity log.** Each change that reached the tenant is one `fs` row of
the activity log, with the action `permission`: `fs logs` shows it. The row
keeps the old role and the new one, as the journal row does.
"""

from __future__ import annotations

import contextlib
import json
from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import git as git_cmd
from fabricsensei.cli import lookup
from fabricsensei.cli.context import EXIT_CLEAN
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.cli.tokens import GLYPH_WARN
from fabricsensei.core import activity, gate, state
from fabricsensei.core.profiles import Profile
from fabricsensei.core.redact import ID_RE, redact_text
from fabricsensei.core.writes import access as access_write
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: Every line a person sees from this command, besides the gate's and the
#: write type's.
HEAD = "access · {where} · {count} role assignment(s) · {admins} admin(s)"
ROW = "  {role:<11} {name} · {kind}{upn}"
UPN = " · {upn}"
NOT_READ = "{where}: the role assignment list could not be read ({call})."
ONE_CHANGE = "--add, --set and --remove: one change per plan — nothing was sent."
NEEDS_ROLE = (
    "--add and --set need --role admin, member, contributor or viewer — "
    "nothing was sent."
)
BAD_ROLE = "--role takes admin, member, contributor or viewer — nothing was sent."
ROLE_ON_REMOVE = "--role does not go with --remove — nothing was sent."
NO_CHANGE = "--role and --principal-type need --add or --set — nothing was sent."
PLAN_NO_CHANGE = "--plan needs --add, --set or --remove — nothing was sent."
TYPE_ON_ADD_ONLY = "--principal-type goes with --add only — nothing was sent."
NEEDS_TYPE = (
    "--add needs --principal-type user, group, service-principal or "
    "service-principal-profile — nothing was sent."
)
ADD_BY_ID = (
    "--add takes the principal's object id (a UUID): fs looks up no name and no "
    "email (no Graph call) — nothing was sent."
)
NO_PRINCIPAL = "{where} has no role assignment for {given!r} — nothing was sent."
NOT_LOGGED = (
    "{glyph} the change is in the write journal, but not in the activity log "
    "({detail})."
)
TWO_PRINCIPALS = (
    "{given!r} names more than one principal on {where}: {places} — pass the "
    "object id. Nothing was sent."
)

#: What `unanswered` names.
UNANSWERED_FLAGS = access_write.REFUSED_FLAGS
UNANSWERED_PRINCIPAL = access_write.REFUSED_PRINCIPAL
UNANSWERED_AMBIGUOUS = lookup.UNANSWERED_AMBIGUOUS

ScopeArgument = Annotated[
    str,
    typer.Argument(
        help="client/workspace — e.g. acme/dev. The workspace is a linked name.",
        show_default=False,
    ),
]
AddOption = Annotated[
    str | None,
    typer.Option(
        "--add",
        help="Give a principal a role: its object id. Needs --principal-type "
        "and --role.",
    ),
]
SetOption = Annotated[
    str | None,
    typer.Option(
        "--set",
        help="Change the role of a principal that has one: its object id, user "
        "principal name or display name. Needs --role.",
    ),
]
RemoveOption = Annotated[
    str | None,
    typer.Option(
        "--remove",
        help="Take a principal's role away: its object id, user principal name "
        "or display name.",
    ),
]
RoleOption = Annotated[
    str | None,
    typer.Option("--role", help="admin, member, contributor or viewer."),
]
TypeOption = Annotated[
    str | None,
    typer.Option(
        "--principal-type",
        help="With --add: user, group, service-principal or "
        "service-principal-profile.",
    ),
]


def _flags(
    add: str | None,
    set_: str | None,
    remove: str | None,
    role: str | None,
    principal_type: str | None,
) -> tuple[str, str, str, str] | None:
    """The one change the flags name, as (action, principal, role, type), or
    `None` for the read. A bad set of flags exits 2 before any read."""
    named = [
        (action, value)
        for action, value in (
            (access_write.ACTION_ADD, add),
            (access_write.ACTION_SET, set_),
            (access_write.ACTION_REMOVE, remove),
        )
        if value is not None
    ]
    if len(named) > 1:
        raise lookup.NotFound(UNANSWERED_FLAGS, ONE_CHANGE)
    if not named:
        if role is not None or principal_type is not None:
            raise lookup.NotFound(UNANSWERED_FLAGS, NO_CHANGE)
        return None
    ((action, principal),) = named
    if action == access_write.ACTION_REMOVE and role is not None:
        raise lookup.NotFound(UNANSWERED_FLAGS, ROLE_ON_REMOVE)
    if action != access_write.ACTION_REMOVE and role is None:
        raise lookup.NotFound(UNANSWERED_FLAGS, NEEDS_ROLE)
    word = access_write.role_of(role or "") if role is not None else ""
    if role is not None and not word:
        raise lookup.NotFound(UNANSWERED_FLAGS, BAD_ROLE)
    kind = ""
    if action != access_write.ACTION_ADD:
        if principal_type is not None:
            raise lookup.NotFound(UNANSWERED_FLAGS, TYPE_ON_ADD_ONLY)
    else:
        kind = access_write.TYPES.get((principal_type or "").strip().lower(), "")
        if not kind:
            raise lookup.NotFound(UNANSWERED_FLAGS, NEEDS_TYPE)
        if not ID_RE.fullmatch(principal.strip()):
            raise lookup.NotFound(UNANSWERED_FLAGS, ADD_BY_ID)
    return action, principal.strip(), word, kind


def _read(profile: Profile, workspace: str) -> tuple[access_write.Assignment, ...]:
    """One fresh read of the role assignment list, every page."""
    where = f"{profile.name}/{workspace}"
    try:
        with estate.open_client(profile, fresh=True) as client:
            return access_write.read_assignments(
                profile.workspace_map[workspace], client.read_path, where
            )
    except RestError as exc:
        call = call_of(str(exc)) or type(exc).__name__
        raise lookup.NotFound(
            lookup.UNANSWERED_READ, NOT_READ.format(where=where, call=call)
        ) from None
    except gate.GateRefused as exc:
        raise lookup.NotFound(exc.reason, exc.message) from None


def _find(
    profile: Profile, workspace: str, given: str
) -> access_write.Assignment:
    """The one assignment a `--set` or a `--remove` names."""
    where = f"{profile.name}/{workspace}"
    found = access_write.matches(_read(profile, workspace), given)
    shown = redact_text(given)
    if not found:
        raise lookup.NotFound(
            UNANSWERED_PRINCIPAL, NO_PRINCIPAL.format(where=where, given=shown)
        )
    if len(found) > 1:
        places = ", ".join(one.short for one in found)
        raise lookup.NotFound(
            UNANSWERED_AMBIGUOUS,
            TWO_PRINCIPALS.format(given=shown, where=where, places=places),
        )
    return found[0]




def _old_and_new(row: Any) -> tuple[str, str, str]:
    """The planned row's label, old role and new role, from the journal."""
    try:
        old = json.loads(row["old_value"] or "{}")
        new = json.loads(row["new_value"] or "{}")
    except ValueError:
        return "", "", ""
    if not isinstance(old, dict) or not isinstance(new, dict) or len(old) != 1:
        return "", "", ""
    what, before = next(iter(old.items()))
    label = str(what).removeprefix(access_write.WHAT.format(label=""))
    return label, str(before), str(new.get(what, ""))


def record_activity(
    profile: Profile,
    workspace_id: str,
    ids: list[int],
    write: access_write.AccessChange,
) -> int:
    """One `permission` row of the activity log for each request of `write`
    that reached the tenant, of this run's journal rows `ids`: `fs logs`
    shows it. A plan, a refusal, a step that was never sent and a step that
    stopped before the tenant answered (a budget, a token, a check of the
    send step) write none (`gate.reached_tenant`). Returns the rows."""
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    with state.state() as db:
        rows = db.execute(
            "SELECT id, operation, old_value, new_value, status, detail FROM "
            f"write_journal WHERE id IN ({marks}) AND profile = ? "
            "AND workspace_id = ? AND operation = ? ORDER BY id",
            (*ids, profile.name, workspace_id, write.operation),
        ).fetchall()
    written = 0
    for row in rows:
        if not gate.reached_tenant(row["status"], row["detail"]):
            continue
        label, before, after = _old_and_new(row)
        name = label.split(" (", 1)[0] if " (" in label else ""
        activity.record(
            activity.Event(
                profile=profile.name,
                tenant_id=profile.tenant_id,
                workspace_id=workspace_id,
                action=activity.ACTION_PERMISSION,
                model=name or None,
                item_id=write.principal_id.lower(),
                detail={
                    "operation": row["operation"],
                    "principal_type": write.principal_type,
                    "before": before,
                    "after": after,
                    "result": "done" if row["status"] == gate.DONE else "failed",
                    "journal_id": row["id"],
                },
            )
        )
        written += 1
    return written


def _print(profile: Profile, workspace: str, rows: Any) -> None:
    where = f"{profile.name}/{workspace}"
    out = console()
    admins = len(access_write.admins(rows))
    out.print(safe_text(HEAD.format(where=where, count=len(rows), admins=admins)))
    for one in rows:
        out.print(
            safe_text(
                ROW.format(
                    role=one.role,
                    name=one.name or one.principal_id,
                    kind=access_write.kind_word(one.kind),
                    upn=UPN.format(upn=one.upn) if one.upn else "",
                )
            )
        )


def access(
    ctx: typer.Context,
    scope: ScopeArgument,
    add: AddOption = None,
    set_: SetOption = None,
    remove: RemoveOption = None,
    role: RoleOption = None,
    principal_type: TypeOption = None,
    plan_hash: cli_gate.PlanHashOption = None,
    plan: cli_gate.PlanOption = False,
) -> None:
    """Who can reach a workspace: list its roles, or add, change or remove one
    principal's role through the write gate."""
    cli_gate.plan_flags(plan, plan_hash)
    context, profile, workspace = git_cmd._scope(ctx, scope)
    try:
        change = _flags(add, set_, remove, role, principal_type)
        if change is None and plan:
            raise lookup.NotFound(UNANSWERED_FLAGS, PLAN_NO_CHANGE)
    except lookup.NotFound as exc:
        raise lookup._stop(exc) from None
    if change is None:
        try:
            rows = _read(profile, workspace)
        except lookup.NotFound as exc:
            raise lookup._stop(exc) from None
        if context.json_mode:
            emit_json(
                {
                    "profile": profile.name,
                    "workspace": workspace,
                    "workspace_id": profile.workspace_map[workspace],
                    "count": len(rows),
                    "admins": len(access_write.admins(rows)),
                    "assignments": [one.to_dict() for one in rows],
                }
            )
        else:
            _print(profile, workspace, rows)
        raise typer.Exit(EXIT_CLEAN)
    action, principal, word, kind = change
    target = gate.Target(profile, workspace)
    try:
        gate.check(target)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    assignment_id = ""
    if action != access_write.ACTION_ADD:
        try:
            found = _find(profile, workspace, principal)
        except lookup.NotFound as exc:
            raise lookup._stop(exc) from None
        principal, assignment_id, kind = found.principal_id, found.id, found.kind
    write = access_write.AccessChange(
        action=action,
        principal_id=principal.lower(),
        principal_type=kind,
        role=word,
        assignment_id=assignment_id,
    )
    ids: list[int] = []
    try:
        code = cli_gate.run_write(
            write,
            target,
            json_mode=context.json_mode,
            plan_hash=plan_hash,
            plan_only=plan,
            journal=ids,
        )
    except KeyboardInterrupt:
        # What reached the tenant is still an activity row; the stop goes on.
        with contextlib.suppress(activity.ActivityError):
            record_activity(profile, target.workspace_id, ids, write)
        raise
    try:
        record_activity(profile, target.workspace_id, ids, write)
    except activity.ActivityError as exc:
        # The journal row stands; only the activity row could not be written.
        console(stderr=True).print(
            safe_text(NOT_LOGGED.format(glyph=GLYPH_WARN, detail=exc))
        )
    raise typer.Exit(code)
