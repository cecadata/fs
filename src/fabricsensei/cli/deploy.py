"""`fs deploy <client>/<workspace> --plan | --confirm` (#79, #80).

`--confirm` (#80) sends the plan through `cli_gate.run_write`: the typed
confirm or the plan hash `--plan` printed, the plan made again (a changed
file is another digest: a stale hash is refused), the sends, the verify of
#113 decision 4, one `fs` activity row per item (`publish`, with the commit,
the env and the actor), and a rollback line when the verify did not see
the deploy. A report bound to a model this deploy creates is not sent: the
done line names `fs deploy <scope> --plan` for the second plan.

`--plan` sends nothing. The plan goes through the write gate (`core/gate.py`):
the write opt-in and the read-only flag before any read, the write switch of
the workspace, then the plan of the `Deploy` write type
(`core/writes/deploy.py`), and a plan hash for `--confirm` (#80).

The order:

1. The scope, the client, `gate.check_tenant`: a refused tenant reads
   nothing, not even the repo.
2. The local rules (`Deploy.local`): no item folder, no `.platform`, a
   local twin, a symlink that leaves the repo, a dynamic datasource, a
   changed file. A failure exits 2 before the tenant is read.
3. The session, the workspace item list, and the whole plan: the name
   rules, the report bindings, the portal changes.
4. Each item: its action, its id, its binding, and `✓` preflight. Then the
   plan hash. Exit 0.

Any preflight failure exits 2, prints every failure with its fix line, and
issues no plan hash. Plain text in the style of `fs clients`: no screen.

The parts are read from the staged copy of #81 (`core/deploy/stage.py`):
the item folders, with the `parameter.yml` swaps of the target's stage.

`fs deploy --check-params` (#81) is the repo side of the same file, for a
pre-commit hook: no scope, no client, no tenant. A value of another env
found in an item file exits 2 with `file:line`. The repo is always `dev`
(#113 §2).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer

from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, app_context
from fabricsensei.cli.render import (
    UNANSWERED_COMMAND,
    amend_json,
    console,
    emit_json,
    safe_text,
    unanswered,
)
from fabricsensei.cli.screens.radar_writes import PaneConfirm
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    NONE_DASH,
    OK_GREEN,
)
from fabricsensei.core import activity, gate, state
from fabricsensei.core.deploy import params as params_core
from fabricsensei.core.deploy import stage as stage_seam
from fabricsensei.core.deploy.plan import (
    ACTION_CREATE,
    ACTION_SKIP,
    ACTION_UPDATE,
    DeployPlan,
    ItemPlan,
)
from fabricsensei.core.deploy.preflight import Failure
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.core.writes import deploy as deploy_write

#: Every line a person sees from this command, besides the gate's own.
BAD_SCOPE = "invalid scope {scope!r}: expected <client>/<workspace>"
NO_WORKSPACE = "{client} links no workspace named {workspace!r}."
NO_FOLDER = "no folder at {path} — pass --path <the repo folder>."
PLAN_ONLY = "`fs deploy` needs --plan (print the plan) or --confirm (send it)."
BOTH = "pass --plan or --confirm, not both."
#: After a send that did not verify (#80, #113 §4): how to go back.
ROLLBACK = (
    "rollback: check out commit {commit} (the last fs deploy of this "
    "workspace) and run `fs deploy {scope} --plan` from it — journal row(s) "
    "{journal_ids} keep each item's old value."
)
ROLLBACK_FIRST = (
    "rollback: no earlier fs deploy of this workspace — journal row(s) "
    "{journal_ids} keep each item's old value; undo it by hand."
)
#: `--plan-hash` without `--confirm`.
HASH_NEEDS_CONFIRM = "--plan-hash runs a plan: pass it with --confirm."
PLAN_HEAD = (
    "deploy plan · {profile}/{workspace} · stage {stage} · {count} item(s): "
    "{create} create · {update} update · {skip} skip"
)
WARN_ROW = "  " + GLYPH_WARN + " {warning}"
ITEM_ROW = "  " + GLYPH_PASS + " {action} · {word} {name} · {held}{binding}"
PARTS_ROW = "      parts: {paths}"
HELD = "id held {item_id}"
NEW_ID = "new id"
BOUND = " · bound to model {model} ({how})"
BOUND_HELD = "by id"
BOUND_WORKSPACE = "in the workspace, by id"
NOTHING = "{glyph} nothing to deploy — the workspace holds what the repo holds."
FAILED_HEAD = (
    "{glyph} preflight failed · {count} failure(s) — no plan hash was issued."
)
FAILED_ROW = "  {glyph} {rule} · {item}{message}"
FIX_ROW = "    fix: {fix}"

#: `fs deploy --check-params` (#81).
NO_SCOPE = "`fs deploy` needs <client>/<workspace>, or --check-params."
NO_PARAMS_FILE = "no parameter.yml in {repo} — nothing to check."
PARAMS_CLEAN = (
    "no value of another env in the item folders — parameter.yml: {entries} "
    "entries."
)
LEAKED = (
    "{count} line(s) hold a value of another env — put the {env} value back; "
    "parameter.yml swaps it at deploy."
)

#: Why the command stopped, as `unanswered` names it.
UNANSWERED_SCOPE = "scope"
UNANSWERED_PROFILE = "profile"
UNANSWERED_PATH = "path"
#: `parameter.yml` cannot be read or applied.
UNANSWERED_PARAMS = "params"
#: An item file holds a value of another env.
UNANSWERED_LITERAL = "prod-literal"


def _fail(message: str, reason: str = UNANSWERED_COMMAND) -> typer.Exit:
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    unanswered(reason, message)
    return typer.Exit(EXIT_ERROR)


def parse_scope(scope: str) -> tuple[str, str]:
    """`(client, workspace)`. An empty part is an error."""
    parts = [part.strip() for part in scope.split("/")]
    if len(parts) != 2 or not all(parts):
        raise ValueError(BAD_SCOPE.format(scope=scope))
    return parts[0], parts[1]


def linked_name(profile: Profile, workspace: str) -> str | None:
    """The linked name of `workspace`, given by its linked name or its id."""
    if workspace in profile.workspace_map:
        return workspace
    for name, workspace_id in profile.workspace_map.items():
        if workspace_id == workspace:
            return name
    return None


def item_line(row: ItemPlan) -> str:
    held = HELD.format(item_id=row.item_id) if row.id_held else NEW_ID
    binding = ""
    if row.binding is not None:
        how = BOUND_WORKSPACE if row.binding.source == "workspace" else BOUND_HELD
        binding = BOUND.format(model=row.binding.model, how=how)
    return ITEM_ROW.format(
        action=row.action,
        word=row.item.word,
        name=row.item.name,
        held=held,
        binding=binding,
    )


def part_list(row: ItemPlan) -> str:
    """The files an item sends, by path in its folder."""
    return ", ".join(part.path for part in row.parts) or NONE_DASH


def _counts(result: DeployPlan) -> dict[str, int]:
    actions = [row.action for row in result.items]
    return {
        action: actions.count(action)
        for action in (ACTION_CREATE, ACTION_UPDATE, ACTION_SKIP)
    }


def plan_lines(target: gate.Target, result: DeployPlan) -> list[str]:
    """The plan as a person reads it: the head, the `⚠` rows first, then one
    row per item in deploy order."""
    counts = _counts(result)
    lines = [
        PLAN_HEAD.format(
            profile=target.profile.name,
            workspace=target.workspace,
            stage=target.stage,
            count=len(result.items),
            **counts,
        ),
        *(WARN_ROW.format(warning=warning) for warning in result.warnings),
        *(
            line
            for row in result.items
            for line in (item_line(row), PARTS_ROW.format(paths=part_list(row)))
        ),
    ]
    return [safe_text(line) for line in lines]


def failure_lines(failures: tuple[Failure, ...]) -> list[str]:
    lines = [FAILED_HEAD.format(glyph=GLYPH_FAIL, count=len(failures))]
    for failure in failures:
        lines.append(
            FAILED_ROW.format(
                glyph=GLYPH_FAIL,
                rule=failure.rule,
                item=f"{failure.item}: " if failure.item else "",
                message=failure.message,
            )
        )
        lines.append(FIX_ROW.format(fix=failure.fix))
    return [safe_text(line) for line in lines]


def payload(
    target: gate.Target, result: DeployPlan, status: str, plan_hash: str | None
) -> dict[str, Any]:
    """The `--json` plan. `schema_version` changes when a key changes."""
    return {
        "schema_version": deploy_write.SCHEMA_VERSION,
        "operation": deploy_write.OPERATION,
        "profile": target.profile.name,
        "workspace": target.workspace,
        "workspace_id": target.workspace_id,
        "stage": target.stage,
        "commit": result.head or None,
        "warnings": list(result.warnings),
        "counts": _counts(result),
        "items": [row.to_dict() for row in result.items],
        "status": status,
        "plan_hash": plan_hash,
    }


def refuse_preflight(
    failures: tuple[Failure, ...], *, json_mode: bool, say: cli_gate.Say | None = None
) -> int:
    """Exit 2: every failure with its fix line, and no plan hash. With `say`
    (the Radar pane, #149) the lines go there, and nothing is printed."""
    refusal = deploy_write.PreflightFailed(failures)
    unanswered(refusal.reason, refusal.message)
    if say is not None:
        for line in failure_lines(failures):
            say(line)
        return EXIT_ERROR
    if json_mode:
        emit_json(
            {
                "schema_version": deploy_write.SCHEMA_VERSION,
                "failures": [failure.to_dict() for failure in failures],
            }
        )
    err = console(stderr=True)
    for line in failure_lines(failures):
        err.print(line)
    return EXIT_ERROR


def plan_deploy(
    write: deploy_write.Deploy, target: gate.Target, *, json_mode: bool
) -> int:
    """The local rules, then the plan through the gate. Returns the exit
    code. The session is closed at the end, whatever the end."""
    local = write.local()
    if local.failures:
        return refuse_preflight(local.failures, json_mode=json_mode)
    out = console(json_mode=json_mode)
    opened: list[cli_gate.Session] = []
    try:
        connection = cli_gate.connect(target, opened)
        plan = gate.make_plan(write, target, connection.read)
    except deploy_write.PreflightFailed as exc:
        return refuse_preflight(exc.failures, json_mode=json_mode)
    except deploy_write.NothingToDeploy as nothing:
        if json_mode:
            emit_json(payload(target, nothing.result, "noop", None))
        else:
            for line in plan_lines(target, nothing.result):
                out.print(line)
            out.print(NOTHING.format(glyph=GLYPH_PASS), style=OK_GREEN)
        return EXIT_CLEAN
    except gate.GateRefused as exc:
        return cli_gate.refuse(exc)
    finally:
        for session in opened:
            session.close()
    # `plan` sets the item plan before it returns a draft.
    result = write.result or DeployPlan((), (), ())
    issued = gate.issue_hash(plan)
    if json_mode:
        emit_json(payload(target, result, "planned", issued))
        return EXIT_CLEAN
    for line in plan_lines(target, result):
        out.print(line)
    out.print(cli_gate.HASH_LINE.format(plan_hash=issued))
    return EXIT_CLEAN


def env_of(target: gate.Target) -> str:
    """The deploy env of the target (#81 `deploy:`), or its stage."""
    names = sorted(
        env
        for env, workspace_id in target.profile.deploy.items()
        if workspace_id == target.workspace_id
    )
    return names[0] if names else target.stage


def _journal_rows(ids: list[int]) -> list[dict[str, Any]]:
    """This run's rows of the write journal, by the ids the gate gave: a
    deploy in another window is never taken for this one."""
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    with state.state() as db:
        rows = db.execute(
            "SELECT id, step, status, detail, old_value FROM write_journal "
            f"WHERE id IN ({marks}) ORDER BY id",
            tuple(ids),
        ).fetchall()
    return [dict(row) for row in rows]


#: The journal states of a step that reached the tenant, or was tried: a
#: rollback line names them.
_TRIED = frozenset({gate.SENT, gate.DONE, gate.FAILED})
#: The journal states of a step the tenant took: only these are a `publish`
#: activity row. A step the tenant refused (`failed`) published nothing.
_TAKEN = frozenset({gate.SENT, gate.DONE})


def record_activity(
    write: deploy_write.Deploy, target: gate.Target, rows: list[dict[str, Any]]
) -> int:
    """One `fs` activity row (`publish`) per item this run sent or tried:
    the item, its id, the actor, and in `detail` the commit, the env and the
    verify. `fs logs` shows it with the source `fs · exact`. Returns the
    rows written; a row the secret guard refuses is left out."""
    result = write.result
    if result is None:
        return 0
    sending = [row for row in result.items if row.action != ACTION_SKIP]
    verify = "ok" if rows and all(r["status"] == gate.DONE for r in rows) else "failed"
    commit = (result.head or "")[:12] or deploy_write.NO_COMMIT
    moment = datetime.now(UTC)
    written = 0
    for row in rows:
        step = int(row["step"])
        # A step the tenant took, or one a stop cut at its send (unknown,
        # taken as reached).
        taken = row["status"] in _TAKEN or gate.interrupted(
            row["status"], row.get("detail")
        )
        if not taken or not 1 <= step <= len(sending):
            continue
        item = sending[step - 1]
        event = activity.Event(
            profile=target.profile.name,
            tenant_id=target.profile.tenant_id,
            workspace_id=target.workspace_id,
            action=activity.ACTION_PUBLISH,
            source=activity.SOURCE_FS,
            when=moment + timedelta(microseconds=step),
            model=item.item.name,
            item_id=write.landed.get(item.label) or item.item_id,
            who=target.profile.microsoft_account or None,
            detail={
                "commit": commit,
                "env": env_of(target),
                "verify": verify,
                "item": item.item.word,
                "journal_row": int(row["id"]),
            },
        )
        try:
            activity.record(event)
        except activity.ActivityError:
            continue
        written += 1
    return written


def rollback_line(target: gate.Target, rows: list[dict[str, Any]]) -> str:
    """How to go back after a send that did not verify: the commit of the
    last `fs` deploy, which the journal rows of this run keep as `before`."""
    ids = ", ".join(str(row["id"]) for row in rows)
    try:
        old = json.loads(rows[0]["old_value"] or "{}")
    except (ValueError, IndexError):
        old = {}
    commit = old.get(deploy_write.COMMIT) if isinstance(old, dict) else None
    if not commit or commit == deploy_write.NO_COMMIT:
        return ROLLBACK_FIRST.format(journal_ids=ids)
    scope = f"{target.profile.name}/{target.workspace}"
    return ROLLBACK.format(commit=str(commit)[:12], scope=scope, journal_ids=ids)


def confirm_deploy(
    write: deploy_write.Deploy,
    target: gate.Target,
    *,
    json_mode: bool,
    plan_hash: str | None,
    screen: PaneConfirm | None = None,
    say: cli_gate.Say | None = None,
) -> int:
    """`--confirm` (#80): the local rules, then the whole gate
    (`cli_gate.run_write`): the typed confirm or the plan hash, the profile
    read again, the plan made again (a changed file is another digest, so a
    stale hash is refused), the sends in deploy order, the verify. Then one
    activity row per item, and a rollback line when the verify did not see
    the deploy. Returns the exit code.

    The Radar workspace card (#149) runs this very path, with its pane
    confirm as `screen` and its `say`: every line goes to the pane. A local
    failure is kept in `write.result`, so the pane can show the refused plan.
    """
    local = write.local()
    if local.failures:
        write.result = local
        return refuse_preflight(local.failures, json_mode=json_mode, say=say)
    ids: list[int] = []
    try:
        code = cli_gate.run_write(
            write,
            target,
            json_mode=json_mode,
            plan_hash=plan_hash,
            screen=screen,
            say=say,
            journal=ids,
        )
    except KeyboardInterrupt:
        # A stop at the send: what reached the tenant is still an activity
        # row, and the stop goes on.
        record_activity(write, target, _journal_rows(ids))
        raise
    except deploy_write.NothingToDeploy as nothing:
        out = console(json_mode=json_mode)
        if json_mode:
            emit_json(payload(target, nothing.result, "noop", None))
        elif say is not None:
            say(NOTHING.format(glyph=GLYPH_PASS))
        else:
            out.print(NOTHING.format(glyph=GLYPH_PASS), style=OK_GREEN)
        return EXIT_CLEAN
    rows = _journal_rows(ids)
    record_activity(write, target, rows)
    if code != EXIT_CLEAN and any(row["status"] in _TRIED for row in rows):
        line = rollback_line(target, rows)
        amend_json({"rollback": line})
        if say is not None:
            say(safe_text(line))
        else:
            console(stderr=True).print(safe_text(line))
    return code


def check_params(root: Path, *, json_mode: bool) -> int:
    """`--check-params`: the repo guard of #81. Returns the exit code."""
    if not root.is_dir():
        raise _fail(NO_FOLDER.format(path=root), UNANSWERED_PATH)
    try:
        result = params_core.check_params(root)
    except params_core.ParamsError as exc:
        raise _fail(str(exc), UNANSWERED_PARAMS) from None
    leaks = list(result.leaks)
    env = params_core.DEV_ENV
    body = {
        "repo": str(root),
        "env": env,
        "parameter_file": result.found,
        "entries": len(result.params.entries),
        "envs": list(result.params.envs),
        "findings": [leak.to_dict() for leak in leaks],
    }
    if leaks:
        message = LEAKED.format(count=len(leaks), env=env)
        if json_mode:
            emit_json({**body, "error": message, "unanswered": [UNANSWERED_LITERAL]})
            return EXIT_ERROR
        for leak in leaks:
            console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(leak.text)}")
        raise _fail(message, UNANSWERED_LITERAL)
    if json_mode:
        emit_json(body)
    elif not result.found:
        console().print(f"{GLYPH_PASS} {safe_text(NO_PARAMS_FILE.format(repo=root))}")
    else:
        entries = len(result.params.entries)
        console().print(f"{GLYPH_PASS} {PARAMS_CLEAN.format(entries=entries)}")
    return EXIT_CLEAN


def deploy(
    ctx: typer.Context,
    scope: Annotated[
        str | None,
        typer.Argument(help="client/workspace — the linked workspace to deploy to.",
                       show_default=False),
    ] = None,
    plan: Annotated[
        bool,
        typer.Option("--plan", help="Print the plan and a plan hash. Sends nothing."),
    ] = False,
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Send the plan: the typed confirm, or the hash --plan printed. "
            "Then verify and journal it.",
        ),
    ] = False,
    plan_hash: cli_gate.PlanHashOption = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check-params",
            help="Check that no item file holds a value parameter.yml swaps in "
            "for another env. No scope, no tenant: for a pre-commit hook.",
        ),
    ] = False,
    path: Annotated[
        Path | None,
        typer.Option(
            "--path",
            help="The repo folder with the item folders. Default: this folder.",
            show_default=False,
        ),
    ] = None,
    take_over: Annotated[
        bool,
        typer.Option(
            "--take-over-portal-changes",
            help="Plan over workspace items changed by someone else since the "
            "last fs deploy. The plan shows a ⚠ row for each.",
        ),
    ] = False,
) -> None:
    """Deploy the repo's items to a workspace: plan, then confirm.

    Reports, models, notebooks and pipelines: create, update or skip, and
    whether the id is held. --plan prints the plan and a plan hash, and
    sends nothing. --confirm sends it through the write gate, verifies the
    ids, the counts and the static datasources, and journals it. Any
    preflight failure exits 2 with a fix line and no plan hash.
    """
    context = app_context(ctx)
    # Usage errors before any read, `--check-params` too (#87): `--plan`
    # with `--plan-hash` (an empty hash counts as given), and `--plan
    # --confirm`.
    cli_gate.plan_flags(plan, plan_hash)
    if plan and confirm:
        raise cli_gate.UsageError(BOTH)
    if check:
        root = (path or Path.cwd()).expanduser()
        raise typer.Exit(check_params(root, json_mode=context.json_mode))
    if plan_hash is not None and not confirm:
        raise _fail(HASH_NEEDS_CONFIRM)
    if not plan and not confirm:
        raise _fail(PLAN_ONLY)
    if scope is None:
        raise _fail(NO_SCOPE, UNANSWERED_SCOPE)
    try:
        client, workspace = parse_scope(scope)
    except ValueError as exc:
        raise _fail(str(exc), UNANSWERED_SCOPE) from None
    try:
        profile = context.store.get(client)
    except ProfileError as exc:
        raise _fail(str(exc), UNANSWERED_PROFILE) from None
    try:
        gate.check_tenant(profile)
    except gate.GateRefused as exc:
        raise typer.Exit(cli_gate.refuse(exc)) from None
    linked = linked_name(profile, workspace)
    if linked is None:
        message = NO_WORKSPACE.format(client=profile.name, workspace=workspace)
        raise _fail(message, gate.REFUSED_WORKSPACE)
    root = (path or Path.cwd()).expanduser()
    if not root.is_dir():
        raise _fail(NO_FOLDER.format(path=root), UNANSWERED_PATH)
    target = gate.Target(profile, linked)
    # The seam of #81, entered once per run: the local rules, the plan and
    # the plan again all read the parts from this one staged folder. A
    # `parameter.yml` the stage cannot apply stops the run before any read.
    try:
        with stage_seam.stage(
            root, target.stage, tmp=None, profile=profile
        ) as staged:
            write = deploy_write.Deploy(
                root=root,
                scope=f"{profile.name}/{linked}",
                take_over=take_over,
                staged=staged,
            )
            if confirm:
                code = confirm_deploy(
                    write, target, json_mode=context.json_mode, plan_hash=plan_hash
                )
            else:
                code = plan_deploy(write, target, json_mode=context.json_mode)
    except params_core.ParamsError as exc:
        raise _fail(str(exc), UNANSWERED_PARAMS) from None
    raise typer.Exit(code)
